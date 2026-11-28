"""Run the Phase 6/9 Gunicorn worker x thread matrix on the disposable stack.

    python load_tests/run_matrix.py --mode baseline --confirm-disposable \
        --report-dir runtime/infra-evidence/phase09

Each cell recreates only the load `app` service with the requested
GUNICORN_WORKERS/GUNICORN_THREADS, waits for /healthz/, runs k6 from the
grafana/k6 image over the private load network, then reconciles persisted data.
Gating is k6's own exit status: nonzero means a threshold failed, and the cell
is reported as failed. The runner never contacts a real provider.

`--mode acceptance` and `--mode final` default to 3 repeats per cell; baseline
uses 1. The report records source hashes and the k6 image digest so two runs
can be compared honestly.
"""

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
K6_DIR = ROOT / "load_tests" / "k6"
K6_IMAGE = "grafana/k6:0.57.0"
APP_IMAGE = "lms-load-app:local"
APP_URL = "http://127.0.0.1:18000"


def _duration_seconds(value):
    text = str(value).strip()
    if text.endswith("m"):
        return int(text[:-1]) * 60
    if text.endswith("s"):
        return int(text[:-1])
    return int(text)

sys.path.insert(0, str(ROOT / "load_tests"))
from preflight import check_marker, load_env, validate  # noqa: E402


def _run(args, env=None, timeout=900, capture=True):
    return subprocess.run(
        args,
        cwd=ROOT,
        env=env,
        timeout=timeout,
        text=True,
        capture_output=capture,
    )


def _compose(env, *args, timeout=900):
    return _run(
        [
            "docker",
            "compose",
            "--project-name",
            "lms-load",
            "-f",
            "load_tests/compose.load.yml",
            "--env-file",
            "load_tests/.env",
            *args,
        ],
        env=env,
        timeout=timeout,
    )


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_fingerprint():
    head = _run(["git", "rev-parse", "HEAD"]).stdout.strip()
    dirty = bool(_run(["git", "status", "--porcelain"]).stdout.strip())
    return {
        "git_head": head,
        "git_dirty": dirty,
        "scenarios": _sha256(K6_DIR / "scenarios.js"),
        "config": _sha256(K6_DIR / "config.js"),
        "auth": _sha256(K6_DIR / "lib" / "auth.js"),
        "users": _sha256(K6_DIR / "users.json"),
    }


def _wait_healthy(seconds=120):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(APP_URL + "/healthz/", timeout=3) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    return False


def _metric(summary, name, key):
    node = summary.get("metrics", {}).get(name, {})
    values = node.get("values", node)
    if not isinstance(values, dict):
        return None
    if key in values:
        return values[key]
    # k6 legacy summary-export stores a rate metric as "value", not "rate".
    if key == "rate" and "value" in values:
        return values["value"]
    return None


def _run_k6(env, cell, repeat, report_dir, scenario, vus, duration, k6_mode, k6_binary, kpi):
    summary_name = "%s-r%d.json" % (cell, repeat)
    summary_path = report_dir / summary_name
    if summary_path.exists():
        summary_path.unlink()
    common = [
        "run",
        "--quiet",
        "--summary-trend-stats=avg,min,med,max,p(90),p(95),p(99)",
        "-e",
        "SCENARIO=%s" % scenario,
        "-e",
        "VUS=%s" % vus,
        "-e",
        "DURATION=%s" % duration,
        "-e",
        "KPI=%s" % kpi,
    ]
    if k6_mode == "host":
        # Native k6 keeps the generator off the 4-vCPU Docker VM.
        command = [
            k6_binary,
            *common,
            "--summary-export=%s" % summary_path,
            "-e",
            "BASE_URL=%s" % APP_URL,
            str(K6_DIR / "scenarios.js"),
        ]
    else:
        command = [
            "docker",
            "run",
            "--rm",
            "--network",
            "lms_load_net",
            "-v",
            "%s:/scripts:ro" % K6_DIR,
            "-v",
            "%s:/reports" % report_dir,
            "-e",
            "BASE_URL=http://lms-load-app:8000",
            K6_IMAGE,
            *common,
            "--summary-export=/reports/%s" % summary_name,
            "/scripts/scenarios.js",
        ]
    started = time.time()
    result = _run(command, env=env, timeout=_duration_seconds(duration) + 300)
    elapsed = round(time.time() - started, 1)
    summary = {}
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    routes = {}
    for key, node in summary.get("metrics", {}).items():
        if not key.startswith("route_"):
            continue
        values = node.get("values", node)
        routes[key] = {
            "p95_ms": values.get("p(95)"),
            "p99_ms": values.get("p(99)"),
        }
    return {
        "repeat": repeat,
        "exit": result.returncode,
        "elapsed_seconds": elapsed,
        "p95_ms": _metric(summary, "http_req_duration", "p(95)"),
        "p99_ms": _metric(summary, "http_req_duration", "p(99)"),
        "rps": _metric(summary, "http_reqs", "rate"),
        "failed_rate": _metric(summary, "http_req_failed", "rate"),
        "checks_passed": _metric(summary, "checks", "passes"),
        "checks_failed": _metric(summary, "checks", "fails"),
        "routes": routes,
        "summary": summary_name if summary else None,
        "stderr": "" if result.returncode == 0 else (result.stderr or result.stdout or "")[-800:],
    }


def _reconcile(env, report_dir, cell):
    command = [
        sys.executable,
        "load_tests/reconcile_load_data.py",
        "--confirm-disposable",
        "--report",
        str(report_dir / ("reconcile-%s.json" % cell)),
    ]
    result = _run(command, env=env, timeout=600)
    return {
        "exit": result.returncode,
        "output": (result.stdout or "")[-1200:],
        "error": (result.stderr or "")[-400:],
    }


def _median(values):
    clean = [value for value in values if isinstance(value, (int, float))]
    return round(statistics.median(clean), 1) if clean else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default="load_tests/.env")
    parser.add_argument(
        "--mode", choices=("baseline", "acceptance", "final"), default="baseline"
    )
    parser.add_argument("--confirm-disposable", action="store_true")
    parser.add_argument("--report-dir", default="runtime/infra-evidence/phase09")
    parser.add_argument("--workers", default="2,3,4")
    parser.add_argument("--threads", default="2,4,8")
    parser.add_argument("--scenario", default="student_browse")
    parser.add_argument(
        "--k6",
        choices=("docker", "host"),
        default="docker",
        help="host runs a native k6 binary outside the Docker VM.",
    )
    parser.add_argument("--k6-binary", default="k6")
    parser.add_argument("--vus", type=int, default=50)
    parser.add_argument("--duration", default="2m")
    parser.add_argument(
        "--kpi",
        choices=("gold", "silver"),
        default="silver",
        help="gold requires p95 < 1s on browse/heartbeat routes.",
    )
    parser.add_argument("--repeats", type=int, default=0)
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--skip-reconcile", action="store_true")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)

    if not args.confirm_disposable:
        raise SystemExit("Refusing to continue without --confirm-disposable.")
    env_path = ROOT / args.env_file
    env = load_env(env_path)
    errors = validate(env)
    if errors:
        for error in errors:
            print("REFUSED: %s" % error, file=sys.stderr)
        return 1
    if not (K6_DIR / "users.json").is_file():
        raise SystemExit(
            "load_tests/k6/users.json is missing. Seed first: "
            "docker compose ... run --rm app python manage.py "
            "seed_load_test_data --confirm-disposable --students N"
        )
    if args.k6 == "host":
        resolved = shutil.which(args.k6_binary)
        if not resolved and not Path(args.k6_binary).is_file():
            raise SystemExit(
                "k6 binary %r was not found. Pass --k6-binary with a full path."
                % args.k6_binary
            )
        args.k6_binary = resolved or args.k6_binary

    repeats = args.repeats or (3 if args.mode in ("acceptance", "final") else 1)
    workers = [int(item) for item in args.workers.split(",") if item.strip()]
    threads = [int(item) for item in args.threads.split(",") if item.strip()]
    report_dir = (ROOT / args.report_dir).resolve()
    report_dir.mkdir(parents=True, exist_ok=True)

    process_env = os.environ.copy()
    process_env.update(env)

    print("up: postgres + redis")
    started = _compose(process_env, "up", "-d", timeout=300)
    if started.returncode != 0:
        print(started.stderr[-800:], file=sys.stderr)
        return 1
    marker = None
    last_error = ""
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            marker = check_marker(env)
            break
        except Exception as error:  # PostgreSQL is still starting.
            last_error = str(error)
            time.sleep(2)
    if marker is None:
        print("marker check failed: %s" % last_error, file=sys.stderr)
        return 1
    print("marker: %s" % marker)

    if not args.no_build:
        print("build: %s (may reuse layers)" % APP_IMAGE)
        built = _run(["docker", "build", "-t", APP_IMAGE, "."], timeout=1800)
        if built.returncode != 0:
            print(built.stderr[-1200:], file=sys.stderr)
            return 1

    if args.seed:
        print("migrate + seed: %d students" % args.seed)
        cell_env = dict(process_env)
        migrated = _compose(cell_env, "run", "--rm", "-T", "app", "python", "manage.py", "migrate", "--noinput")
        if migrated.returncode != 0:
            print(migrated.stderr[-800:], file=sys.stderr)
            return 1
        seeded = _compose(
            cell_env,
            "run",
            "--rm",
            "-T",
            "app",
            "python",
            "manage.py",
            "seed_load_test_data",
            "--confirm-disposable",
            "--students",
            str(args.seed),
        )
        if seeded.returncode != 0:
            print(seeded.stderr[-800:], file=sys.stderr)
            return 1

    try:
        digest = _run(
            ["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", K6_IMAGE]
        ).stdout.strip()
    except Exception:
        digest = ""

    report = {
        "mode": args.mode,
        "scenario": args.scenario,
        "vus": args.vus,
        "duration": args.duration,
        "repeats": repeats,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "source": _source_fingerprint(),
        "k6_image": digest,
        "k6_mode": args.k6,
        "kpi": args.kpi,
        "database": env["POSTGRES_DB"],
        "cells": [],
    }
    if args.k6 == "host":
        report["k6_binary"] = _run([args.k6_binary, "version"]).stdout.strip()

    failed = 0
    for workers_count in workers:
        for threads_count in threads:
            cell = "w%d-t%d" % (workers_count, threads_count)
            print("cell %s" % cell)
            cell_env = dict(process_env)
            cell_env["GUNICORN_WORKERS"] = str(workers_count)
            cell_env["GUNICORN_THREADS"] = str(threads_count)
            up = _compose(
                cell_env,
                "up",
                "-d",
                "--no-deps",
                "--force-recreate",
                "app",
                timeout=300,
            )
            if up.returncode != 0:
                print(up.stderr[-800:], file=sys.stderr)
                failed += 1
                report["cells"].append({"cell": cell, "error": "app did not start"})
                continue
            if not _wait_healthy():
                print("  app health check never passed", file=sys.stderr)
                failed += 1
                report["cells"].append({"cell": cell, "error": "health check failed"})
                continue

            runs = [
                _run_k6(
                    cell_env,
                    cell,
                    repeat + 1,
                    report_dir,
                    args.scenario,
                    args.vus,
                    args.duration,
                    args.k6,
                    args.k6_binary,
                    args.kpi,
                )
                for repeat in range(repeats)
            ]
            reconcile = (
                {"exit": 0, "output": "skipped", "error": ""}
                if args.skip_reconcile
                else _reconcile(process_env, report_dir, cell)
            )
            passed = all(item["exit"] == 0 for item in runs) and reconcile["exit"] == 0
            if not passed:
                failed += 1
            report["cells"].append(
                {
                    "cell": cell,
                    "workers": workers_count,
                    "threads": threads_count,
                    "passed": passed,
                    "p95_ms": _median([item["p95_ms"] for item in runs]),
                    "p99_ms": _median([item["p99_ms"] for item in runs]),
                    "rps": _median([item["rps"] for item in runs]),
                    "failed_rate": _median([item["failed_rate"] for item in runs]),
                    "checks_passed": sum(item["checks_passed"] or 0 for item in runs),
                    "checks_failed": sum(item["checks_failed"] or 0 for item in runs),
                    "runs": runs,
                    "reconcile": reconcile,
                }
            )
            print(
                "  %s p95=%sms p99=%sms rps=%s"
                % (
                    "pass" if passed else "FAIL",
                    _median([item["p95_ms"] for item in runs]),
                    _median([item["p99_ms"] for item in runs]),
                    _median([item["rps"] for item in runs]),
                )
            )

    _compose(process_env, "stop", "app", timeout=120)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_path = report_dir / ("matrix-%s-%s.json" % (args.mode, stamp))
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["failed_cells"] = failed
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print("report: %s" % report_path)
    print("failed cells: %d" % failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
