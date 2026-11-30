"""Write the quiz-user pool used by the final_quiz_storm load scenario.

The pool is the set of active students enrolled in each sample quiz's year
level who have not submitted that quiz yet. It is written as the JSON list the
k6 scenario expects. Refuses any database that is not named ``lms_load_*``.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from management_system.models import CourseOffering, Grade, User


class Command(BaseCommand):
    help = "Write load_tests/k6/quiz-users.json from unsubmitted sample-quiz students."

    def add_arguments(self, parser):
        parser.add_argument("--confirm-disposable", action="store_true")
        parser.add_argument("--levels", default="2,3")
        parser.add_argument("--per-level", type=int, default=220)
        parser.add_argument("--users", default="load_tests/k6/users.json")
        parser.add_argument("--output", default="load_tests/k6/quiz-users.json")

    def handle(self, *args, **options):
        if not options["confirm_disposable"]:
            raise CommandError("Refusing without --confirm-disposable.")
        name = str(connection.settings_dict.get("NAME") or "")
        if not name.startswith("lms_load_"):
            raise CommandError("Refusing %r; expected a lms_load_* database." % name)

        samples = json.loads(
            Path(options["users"]).read_text(encoding="utf-8")
        ).get("samples", {})
        result = []
        for level in [item.strip() for item in options["levels"].split(",") if item.strip()]:
            sample = samples.get(level)
            if not sample:
                raise CommandError("No sample offering for level %s." % level)
            offering = CourseOffering.objects.get(pk=sample["offering_id"])
            taken = Grade.objects.filter(quiz_id=sample["quiz_id"]).values("user_id")
            usernames = (
                User.objects.filter(
                    role__role="student",
                    is_active=True,
                    enrollments__academic_year_level_id=(
                        offering.academic_year_level_id
                    ),
                    enrollments__status="active",
                )
                .exclude(pk__in=taken)
                .order_by("pk")
                .values_list("username", flat=True)[: options["per_level"]]
            )
            result.extend(
                {"username": username, "level": int(level)} for username in usernames
            )
        if not result:
            raise CommandError("No unsubmitted students found; check the seed.")

        Path(options["output"]).write_text(json.dumps(result), encoding="utf-8")
        self.stdout.write(
            "wrote %s users for levels %s to %s"
            % (len(result), options["levels"], options["output"])
        )
