"""Read-only Cloudflare edge-gate verification.

This command never calls a mutating Cloudflare endpoint. It performs GET
requests against the transform and firewall phases, compares them with the
canonical builders in media_gate, and optionally tests the live 200/403 matrix
with the committed current/previous token pair.

Run it inside the running application container so settings and the database
come from the same environment:

    docker compose --env-file .compose.env -f compose.application.yml \
        exec lms-app-blue python manage.py check_edge_rules \
        --segment-key 'First Year/Academic Year - 2025-2026/.../Audio Segments/00001.ts'

No token value is printed. Pass --skip-api or --skip-live to narrow the check.
"""

import json
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from management_system import media_gate
from management_system.models import MediaGateToken


class Command(BaseCommand):
    help = "Read-only check of the Cloudflare media gate rules and live 200/403 matrix."

    def add_arguments(self, parser):
        parser.add_argument(
            "--segment-key",
            default="",
            help="Existing R2 segment object key for the live matrix (no default).",
        )
        parser.add_argument(
            "--skip-api",
            action="store_true",
            help="Do not read the Cloudflare rulesets; only run the live matrix.",
        )
        parser.add_argument(
            "--skip-live",
            action="store_true",
            help="Do not request the CDN; only compare the rulesets.",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=15.0,
            help="Network timeout in seconds (default 15).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Print one JSON document instead of text lines.",
        )

    def _token_label(self, token):
        if not token:
            return "none"
        return "%s...(%d)" % (token[:4], len(token))

    def _live_matrix(self, base_url, current, previous, segment_key, timeout):
        safe_key = quote(segment_key, safe="/")
        stale = "A" * 16
        urls = {
            "current": "%s%s%s/%s" % (base_url, media_gate.GATE_PREFIX, current, safe_key),
            "previous": "%s%s%s/%s" % (base_url, media_gate.GATE_PREFIX, previous, safe_key)
            if previous
            else "",
            "stale": "%s%s%s/%s" % (base_url, media_gate.GATE_PREFIX, stale, safe_key),
            "raw": "%s/%s" % (base_url, safe_key),
            "root": "%s/" % base_url,
            "private": "%s/applications/1/x.png" % base_url,
        }
        results = {}
        for name, url in urls.items():
            if not url:
                results[name] = "skipped"
                continue
            try:
                response = requests.get(
                    url,
                    headers={"Range": "bytes=0-0"},
                    timeout=timeout,
                    allow_redirects=False,
                )
                results[name] = response.status_code
            except requests.RequestException:
                results[name] = "network_error"
        return results

    def _compare_rules(self, zone_id, api_token, host, current, previous):
        transform_live = media_gate._phase_rules(zone_id, media_gate.GATE_PHASE, api_token)
        firewall_live = media_gate._phase_rules(zone_id, media_gate.WAF_PHASE, api_token)
        drift = []
        for rule in media_gate.transform_rules(host, current, previous):
            if not media_gate._rule_published(transform_live, rule["ref"], rule):
                drift.append(rule["ref"])
        deny = media_gate.static_waf_rule(host)
        if not media_gate._rule_published(firewall_live, deny["ref"], deny):
            drift.append(deny["ref"])
        published_refs = sorted(
            str(rule.get("ref")) for rule in transform_live + firewall_live if rule.get("ref")
        )
        return drift, published_refs

    def handle(self, *args, **options):
        row = MediaGateToken.load()
        if row is None:
            raise CommandError("No committed MediaGateToken pair exists; publish a token first.")

        current = row.current_token
        previous = row.previous_token
        host = str(getattr(settings, "CLOUDFLARE_WAF_HOST", "") or "").strip().lower()
        if not host:
            raise CommandError("CLOUDFLARE_WAF_HOST is empty.")

        report = {
            "host": host,
            "current_token": self._token_label(current),
            "previous_token": self._token_label(previous),
            "drift": [],
            "published_refs": [],
            "live": {},
            "segment_key": "",
        }
        failures = []

        if not options["skip_api"]:
            zone_id, api_token, host = media_gate._cloudflare_settings()
            drift, refs = self._compare_rules(zone_id, api_token, host, current, previous)
            report["drift"] = drift
            report["published_refs"] = refs
            if drift:
                failures.append("rule drift: " + ", ".join(drift))

        segment_key = str(options["segment_key"] or "").strip()
        if not options["skip_live"] and segment_key:
            try:
                normalized = media_gate.normalize_segment_key(segment_key)
            except Exception as exc:
                raise CommandError("Invalid segment key: %s" % exc) from exc
            base_url = media_gate._edge_base_url()
            report["segment_key"] = normalized
            live = self._live_matrix(
                base_url, current, previous, normalized, options["timeout"]
            )
            report["live"] = live
            if live.get("current") not in (200, 206):
                failures.append("current token did not return 200/206")
            if previous and live.get("previous") not in (200, 206):
                failures.append("previous token did not return 200/206")
            for name in ("stale", "raw", "root", "private"):
                if live.get(name) != 403:
                    failures.append("%s did not return 403" % name)
        elif not options["skip_live"]:
            report["live"] = {"skipped": "no --segment-key supplied"}

        report["ok"] = not failures
        report["failures"] = failures

        if options["json"]:
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        else:
            self.stdout.write("host: %s" % report["host"])
            self.stdout.write("current token: %s" % report["current_token"])
            self.stdout.write("previous token: %s" % report["previous_token"])
            if report["published_refs"]:
                self.stdout.write("published rule refs: %s" % ", ".join(report["published_refs"]))
            if report["drift"]:
                self.stdout.write("drift: %s" % ", ".join(report["drift"]))
            elif not options["skip_api"]:
                self.stdout.write("rules: match the canonical builders")
            if report["live"]:
                for name, status in report["live"].items():
                    self.stdout.write("live %-9s %s" % (name, status))
            for failure in failures:
                self.stdout.write("FAIL: %s" % failure)
            self.stdout.write("OK" if not failures else "FAILED")

        if failures:
            raise SystemExit(1)
