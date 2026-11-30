"""Create authenticated sessions for load-test users on a disposable database.

Reads a JSON list of usernames on stdin and writes a JSON list of
``{username, sessionid, csrftoken}``. The sessions are created by the same
Django process/secret as the running app, so they are valid for k6. Refuses
any database not named ``lms_load_*`` and requires ``--confirm-disposable``.
"""

import json
import secrets
import string
import sys

from django.contrib.sessions.backends.cached_db import SessionStore
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from management_system.models import User


class Command(BaseCommand):
    help = "Create valid sessions for load-test users inside the app container."

    def add_arguments(self, parser):
        parser.add_argument("--confirm-disposable", action="store_true")
        parser.add_argument(
            "--stdin",
            action="store_true",
            help="Read the username JSON list from stdin (default).",
        )

    def handle(self, *args, **options):
        if not options["confirm_disposable"]:
            raise CommandError("Refusing without --confirm-disposable.")
        name = str(connection.settings_dict.get("NAME") or "")
        if not name.startswith("lms_load_"):
            raise CommandError("Refusing %r; expected a lms_load_* database." % name)
        payload = json.load(sys.stdin)
        usernames = payload if isinstance(payload, list) else payload.get("usernames", [])
        users = User.objects.in_bulk(usernames, field_name="username")
        created = []
        for username in usernames:
            user = users.get(username)
            if user is None or not user.is_active:
                continue
            session = SessionStore()
            session["_auth_user_id"] = str(user.pk)
            session["_auth_user_backend"] = "django.contrib.auth.backends.ModelBackend"
            session["_auth_user_hash"] = user.get_session_auth_hash()
            session.create()
            csrf = "".join(
                secrets.choice(string.ascii_letters + string.digits) for _ in range(32)
            )
            created.append(
                {
                    "username": user.username,
                    "sessionid": session.session_key,
                    "csrftoken": csrf,
                }
            )
        json.dump(created, sys.stdout)
