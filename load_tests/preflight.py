"""Validate a disposable load-test environment without importing Django.

    python load_tests/preflight.py --env-file load_tests/.env --confirm-disposable

Add --check-database after the load stack is up; it proves the marker table
exists so the guarded seeder cannot touch a database the harness did not create.

This is the safety gate for Phase 6. It refuses anything that looks like the
production database, Redis, storage, edge or site, before any Django import.
"""

import argparse
import re
import sys
import urllib.parse
from pathlib import Path

LOAD_DB_RE = re.compile(r"lms_load_[a-z0-9_]+")
DEFAULT_HOSTS = "lms-load-postgres,127.0.0.1,localhost"
FORBIDDEN_SECRETS = (
    "CLOUDFLARE_API_TOKEN",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_ENDPOINT_URL",
    "VAPID_PRIVATE_KEY",
    "EXPO_PUSH_ACCESS_TOKEN",
)
LOCAL_HOSTS = {"127.0.0.1", "localhost", "lms-load-postgres", "lms-load-app"}
MARKER_SQL = "SELECT seeded_at FROM lms_load_marker WHERE token = %s"
MARKER_TOKEN = "lms-load-disposable:v1"


def load_env(path):
    """Parse KEY=VALUE lines into a dict. Last assignment wins; no expansion."""
    values = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _url_host(value):
    try:
        return (urllib.parse.urlsplit(value).hostname or "").lower()
    except ValueError:
        return ""


def validate(env):
    """Return a list of hard failures for the effective load environment."""
    errors = []

    name = env.get("POSTGRES_DB", "")
    user = env.get("POSTGRES_USER", "")
    host = env.get("POSTGRES_HOST", "")
    if not LOAD_DB_RE.fullmatch(name):
        errors.append("POSTGRES_DB must match lms_load_* (got %r)." % name)
    if not LOAD_DB_RE.fullmatch(user):
        errors.append("POSTGRES_USER must match lms_load_* (got %r)." % user)
    if not env.get("POSTGRES_PASSWORD"):
        errors.append("POSTGRES_PASSWORD is required.")
    allowed = [
        item.strip()
        for item in env.get("LOAD_TEST_ALLOWED_HOSTS", DEFAULT_HOSTS).split(",")
        if item.strip()
    ]
    if host not in allowed:
        errors.append(
            "POSTGRES_HOST %r is not in LOAD_TEST_ALLOWED_HOSTS (%s)."
            % (host, ", ".join(allowed))
        )
    if env.get("ALLOW_DISPOSABLE_LOAD_SEED") != "1":
        errors.append("ALLOW_DISPOSABLE_LOAD_SEED must be 1.")
    if str(env.get("DJANGO_DEBUG", "")).lower() in {"true", "1", "yes"}:
        errors.append("DJANGO_DEBUG must stay false for load runs.")

    site = env.get("DJANGO_SITE_DOMAIN", "")
    if "bibleinstitute" in site.lower():
        errors.append("DJANGO_SITE_DOMAIN points at the production site.")
    if _url_host(site) not in LOCAL_HOSTS and _url_host(site):
        errors.append("DJANGO_SITE_DOMAIN must be a local/load host (got %r)." % site)
    if site.startswith("http://"):
        for key in ("DJANGO_SESSION_COOKIE_SECURE", "DJANGO_CSRF_COOKIE_SECURE"):
            if str(env.get(key, "")).lower() in {"true", "1", "yes"}:
                errors.append(
                    "%s must be False over plain HTTP or the login POST loses its cookie."
                    % key
                )
    django_hosts = env.get("DJANGO_ALLOWED_HOSTS", "")
    if "bibleinstitute-eg.org" in django_hosts:
        errors.append("DJANGO_ALLOWED_HOSTS contains the production domain.")

    for key in FORBIDDEN_SECRETS:
        if env.get(key):
            errors.append("%s must be empty for a local load run." % key)

    edge = env.get("MEDIA_EDGE_BASE_URL", "")
    if edge and "example.invalid" not in edge:
        errors.append("MEDIA_EDGE_BASE_URL must be empty or *.example.invalid.")

    for key in ("REDIS_URL", "REDIS_CACHE_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
        value = env.get(key, "")
        if value and _url_host(value) not in LOCAL_HOSTS:
            errors.append("%s must point at a local/load host (got %r)." % (key, value))

    for key, value in env.items():
        if "bibleinstitute-eg.org" in value:
            errors.append("%s contains the production domain." % key)

    return list(dict.fromkeys(errors))


def check_marker(env):
    """Connect once and prove the harness marker row exists."""
    import psycopg2

    connection = psycopg2.connect(
        dbname=env["POSTGRES_DB"],
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        host=env["POSTGRES_HOST"],
        port=env.get("POSTGRES_PORT", "5432"),
        connect_timeout=5,
    )
    try:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(MARKER_SQL, [MARKER_TOKEN])
            row = cursor.fetchone()
    finally:
        connection.close()
    if not row:
        raise SystemExit(
            "Marker token %r is missing from %s. Create the load stack from "
            "load_tests/compose.load.yml; the seeder never creates the marker."
            % (MARKER_TOKEN, env["POSTGRES_DB"])
        )
    return row[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default="load_tests/.env")
    parser.add_argument("--confirm-disposable", action="store_true")
    parser.add_argument(
        "--check-database",
        action="store_true",
        help="Also connect and verify the lms_load_marker row.",
    )
    args = parser.parse_args(argv)

    if not args.confirm_disposable:
        raise SystemExit("Refusing to continue without --confirm-disposable.")
    if not Path(args.env_file).is_file():
        raise SystemExit(
            "Missing %s. Copy load_tests/.env.example and review every line."
            % args.env_file
        )

    env = load_env(args.env_file)
    errors = validate(env)
    if errors:
        for error in errors:
            print("REFUSED: %s" % error, file=sys.stderr)
        return 1

    seeded_at = check_marker(env) if args.check_database else None
    print(
        "preflight ok: db=%s user=%s host=%s port=%s%s"
        % (
            env["POSTGRES_DB"],
            env["POSTGRES_USER"],
            env["POSTGRES_HOST"],
            env.get("POSTGRES_PORT", "5432"),
            " marker=%s" % seeded_at if seeded_at else "",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
