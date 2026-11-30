"""Guarded 100k-student load-test seed for a disposable PostgreSQL database.

Hard guards (all must pass before a single row is written):
  - ALLOW_DISPOSABLE_LOAD_SEED=1
  - --confirm-disposable
  - PostgreSQL, not SQLite
  - database name starts with lms_load_
  - database user starts with lms_load_
  - database host is in LOAD_TEST_ALLOWED_HOSTS
  - public.lms_load_marker exists and contains MARKER_TOKEN

The harness creates the marker and the database. This command never creates the
marker, so a normal development or production database cannot be seeded by
accident.

Seed shape: 5 academic years, 3 levels, 50 courses and offerings per year,
8 published lessons and 8 weekly + 1 final quiz per offering, student/graduate
enrollments, a bounded set of grades/submissions and lesson progress.

Example:
    ALLOW_DISPOSABLE_LOAD_SEED=1 python manage.py seed_load_test_data \
        --confirm-disposable --students 5000

Reset (only on an already marked disposable database):
    ALLOW_DISPOSABLE_LOAD_SEED=1 python manage.py seed_load_test_data \
        --confirm-disposable --reset --students 5000
"""

import json
import os
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    Grade,
    LectureProgress,
    Lesson,
    Level,
    MediaGateToken,
    PublicationStatus,
    Question,
    Quiz,
    QuizType,
    Role,
    Submission,
    User,
)

MARKER_TABLE = "lms_load_marker"
MARKER_TOKEN = "lms-load-disposable:v1"
MIN_STUDENTS = 100
MAX_STUDENTS = 200000
DEFAULT_PASSWORD = "LoadTest!234"


class Command(BaseCommand):
    help = "Seed a guarded, disposable PostgreSQL database for k6 load tests."

    def add_arguments(self, parser):
        parser.add_argument("--students", type=int, default=100000)
        parser.add_argument("--batch-size", type=int, default=2000)
        parser.add_argument("--password", default=DEFAULT_PASSWORD)
        parser.add_argument(
            "--output",
            default="load_tests/k6/users.json",
            help="Credential file for k6 (gitignored by default).",
        )
        parser.add_argument("--confirm-disposable", action="store_true")
        parser.add_argument("--reset", action="store_true")
        parser.add_argument("--check", action="store_true")

    # -- guards ---------------------------------------------------------
    def _db_settings(self):
        return connection.settings_dict

    def _marker_table_exists(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('public.%s')" % MARKER_TABLE)
            return cursor.fetchone()[0] is not None

    def _marker_state(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT seeded_at FROM %s WHERE token = %%s" % MARKER_TABLE,
                [MARKER_TOKEN],
            )
            row = cursor.fetchone()
        if row is None:
            return False, None
        return True, row[0]

    def _guard(self, options):
        db = self._db_settings()
        name = str(db.get("NAME") or "")
        user = str(db.get("USER") or "")
        host = str(db.get("HOST") or "")
        allowlist = {
            item.strip()
            for item in os.environ.get(
                "LOAD_TEST_ALLOWED_HOSTS",
                "lms-load-postgres,127.0.0.1,localhost",
            ).split(",")
            if item.strip()
        }

        if os.environ.get("ALLOW_DISPOSABLE_LOAD_SEED") != "1":
            raise CommandError("ALLOW_DISPOSABLE_LOAD_SEED=1 is required.")
        if not options["confirm_disposable"]:
            raise CommandError("--confirm-disposable is required.")
        if connection.vendor != "postgresql":
            raise CommandError("SQLite and other backends are refused; PostgreSQL is required.")
        if not re.fullmatch(r"lms_load_[a-z0-9_]+", name):
            raise CommandError("Database name must match lms_load_<lowercase>.")
        if not re.fullmatch(r"lms_load_[a-z0-9_]+", user):
            raise CommandError("Database user must match lms_load_<lowercase>.")
        if host not in allowlist:
            raise CommandError(
                "Database host %r is not in LOAD_TEST_ALLOWED_HOSTS (%s)."
                % (host, ", ".join(sorted(allowlist)))
            )
        if options["students"] < MIN_STUDENTS or options["students"] > MAX_STUDENTS:
            raise CommandError(
                "--students must be between %d and %d." % (MIN_STUDENTS, MAX_STUDENTS)
            )
        if options["batch_size"] < 100 or options["batch_size"] > 10000:
            raise CommandError("--batch-size must be between 100 and 10000.")
        if not options["password"]:
            raise CommandError("--password must not be empty.")
        if not self._marker_table_exists():
            raise CommandError(
                "Marker table public.%s is missing. Create it with:\n"
                "  CREATE TABLE %s (token text PRIMARY KEY, seeded_at timestamptz);\n"
                "  INSERT INTO %s (token) VALUES ('%s') ON CONFLICT DO NOTHING;"
                % (MARKER_TABLE, MARKER_TABLE, MARKER_TABLE, MARKER_TOKEN)
            )
        found, seeded_at = self._marker_state()
        if not found:
            raise CommandError(
                "Marker token %r is missing from public.%s."
                % (MARKER_TOKEN, MARKER_TABLE)
            )
        if seeded_at is not None:
            if options["reset"]:
                return
            if options["check"]:
                self._already_seeded = True
                return
            raise CommandError(
                "This marked load database already contains a seed. "
                "Use --reset to replace it."
            )

    def _reset(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename LIKE 'management_system_%%'"
            )
            tables = [row[0] for row in cursor.fetchall()]
            if not tables:
                return
            quoted = ", ".join(connection.ops.quote_name(table) for table in tables)
            cursor.execute("TRUNCATE TABLE %s CASCADE" % quoted)

    # -- data helpers ---------------------------------------------------
    def _roles(self):
        roles = {}
        for value in ("admin", "staff", "student"):
            role, _created = Role.objects.get_or_create(role=value)
            roles[value] = role
        return roles

    def _users(self, roles, options):
        hashed = make_password(options["password"])
        now = timezone.now()
        admin = User.objects.create(
            username="lmsload_admin",
            email="lmsload_admin@load.invalid",
            first_name="Load",
            last_name="Admin",
            password=hashed,
            role=roles["admin"],
            is_staff=True,
            is_superuser=True,
            is_active=True,
            application_status="active",
            study_mode="offline",
            joined_date=date(2022, 9, 1),
            date_joined=now,
        )
        staff = User.objects.create(
            username="lmsload_staff",
            email="lmsload_staff@load.invalid",
            first_name="Load",
            last_name="Staff",
            password=hashed,
            role=roles["staff"],
            is_staff=True,
            is_superuser=False,
            is_active=True,
            application_status="active",
            study_mode="offline",
            joined_date=date(2022, 9, 1),
            date_joined=now,
        )
        return admin, staff, hashed

    def _years(self, levels):
        years = []
        for index, start_year in enumerate(range(2022, 2027)):
            year = AcademicYear.objects.create(
                name="%d/%d" % (start_year, start_year + 1),
                starts_on=date(start_year, 9, 1),
                ends_on=date(start_year + 1, 6, 30),
                is_active=start_year == 2026,
                ordering=start_year,
                graduation_level=levels[3],
                created_at=timezone.now(),
            )
            years.append(year)
        return years

    def _levels(self):
        levels = {}
        for number in (1, 2, 3):
            levels[number] = Level.objects.create(
                ordering=number,
                name_en="Level %d" % number,
                name_ar="المستوى %d" % number,
                created_at=timezone.now(),
            )
        return levels

    def _year_levels(self, years, levels):
        links = {}
        for year in years:
            for number in (1, 2, 3):
                link = AcademicYearLevel.objects.create(
                    academic_year=year,
                    level=levels[number],
                )
                links[(year.pk, number)] = link
        return links

    def _seed(self, options):
        now = timezone.now()
        roles = self._roles()
        admin, staff, hashed = self._users(roles, options)
        MediaGateToken.objects.update_or_create(
            singleton="default",
            defaults={
                "current_token": "A" * 16,
                "previous_token": "B" * 16,
                "current_started_at": now,
            },
        )
        levels = self._levels()
        years = self._years(levels)
        year_levels = self._year_levels(years, levels)
        active_year_index = 4

        courses = []
        for number in range(1, 51):
            level_number = 1 if number <= 15 else 2 if number <= 30 else 3
            courses.append(
                Course.objects.create(
                    name="[LOAD] Course %02d" % number,
                    description="Disposable load-test course %d." % number,
                    instructor="Load Test",
                    level=levels[level_number],
                )
            )

        offerings = []
        for year_index, year in enumerate(years):
            for course in courses:
                link = year_levels[(year.pk, course.level.ordering)]
                offerings.append(
                    CourseOffering(
                        course=course,
                        academic_year_level=link,
                        instructor="Load Test",
                        status=PublicationStatus.PUBLISHED,
                        created_at=now,
                    )
                )
        offerings = CourseOffering.objects.bulk_create(offerings, batch_size=500)
        self.stdout.write("created %d course offerings" % len(offerings))

        lessons = []
        for offering in offerings:
            for part in range(1, 9):
                links = [
                    {
                        "id": "load-%s-%s-v%d" % (offering.pk, part, number),
                        "file_type": "video" if number in (1, 3) else "audio",
                        "part_id": "p%d" % (1 if number in (1, 2) else 2),
                        "media_key": "load/%s/%s/part%s-%d.m3u8"
                        % (offering.pk, part, "p1" if number in (1, 2) else "p2", number),
                    }
                    for number in (1, 2, 3, 4)
                ]
                lessons.append(
                    Lesson(
                        name="[LOAD] Lesson %02d" % part,
                        description="Disposable load-test lesson.",
                        links=json.dumps(links),
                        course_offering=offering,
                        status=PublicationStatus.PUBLISHED,
                        opening_date=now - timedelta(days=30),
                        created_date=now.date(),
                        updated_date=now.date(),
                        publication_event_version=1,
                    )
                )
        lessons = Lesson.objects.bulk_create(lessons, batch_size=1000)
        self.stdout.write("created %d lessons" % len(lessons))

        weekly_type, _ = QuizType.objects.get_or_create(
            code="weekly",
            defaults={"name_en": "Weekly", "name_ar": "أسبوعي"},
        )
        final_type, _ = QuizType.objects.get_or_create(
            code="final",
            defaults={"name_en": "Final", "name_ar": "نهائي"},
        )
        quizzes = []
        for offering in offerings:
            for number in range(1, 10):
                final = number == 9
                quizzes.append(
                    Quiz(
                        name="[LOAD] %s Quiz %02d" % ("Final" if final else "Weekly", number),
                        quiz_type=final_type if final else weekly_type,
                        course_offering=offering,
                        status=PublicationStatus.PUBLISHED,
                        total_grade=100 if final else 20,
                        opening_date=now - timedelta(days=7),
                        closing_date=now + timedelta(days=7),
                        duration_minutes=0,
                        reminders_enabled=False,
                        publication_event_version=1,
                        created_date=now.date(),
                    )
                )
        quizzes = Quiz.objects.bulk_create(quizzes, batch_size=1000)
        self.stdout.write("created %d quizzes" % len(quizzes))

        questions = []
        for quiz in quizzes:
            count = 100 if quiz.quiz_type_id == final_type.pk else 20
            for number in range(1, count + 1):
                questions.append(
                    Question(
                        quiz=quiz,
                        title="Question %d" % number,
                        correct_answer="A",
                        question_type="mcq",
                        choices="A\nB\nC\nD",
                        config={},
                        grade=1,
                        auto_grade=True,
                    )
                )
        Question.objects.bulk_create(questions, batch_size=2000)
        self.stdout.write("created %d questions" % len(questions))

        # Users in batches; keep only (id, index) so memory stays bounded.
        students = []
        batch = []
        for index in range(1, options["students"] + 1):
            batch.append(
                User(
                    username="lmsload_%06d" % index,
                    email="lmsload_%06d@load.invalid" % index,
                    first_name="Load",
                    last_name="Student %06d" % index,
                    password=hashed,
                    role=roles["student"],
                    is_staff=False,
                    is_superuser=False,
                    is_active=True,
                    application_status="active",
                    study_mode="online" if index % 5 else "offline",
                    joined_date=date(2022, 9, 1),
                    date_joined=now,
                )
            )
            if len(batch) >= options["batch_size"]:
                created = User.objects.bulk_create(batch, batch_size=options["batch_size"])
                students.extend((item.pk, item.username) for item in created)
                batch = []
                if len(students) % 20000 == 0:
                    self.stdout.write("created %d students" % len(students))
        if batch:
            created = User.objects.bulk_create(batch, batch_size=options["batch_size"])
            students.extend((item.pk, item.username) for item in created)
        self.stdout.write("created %d students" % len(students))

        # Enrollments: historical completed years plus one current active year.
        enrollments = []
        for position, (user_id, _username) in enumerate(students):
            index = position + 1
            graduate = index % 4 == 0
            level_number = 3 if graduate else 1 + (index % 3)
            if graduate:
                for year_index in range(5):
                    enrollments.append(
                        Enrollment(
                            student_id=user_id,
                            academic_year_level=year_levels[(years[year_index].pk, min(year_index + 1, 3))],
                            course_offering=None,
                            enrollment_type=Enrollment.Type.NORMAL,
                            status=Enrollment.Status.COMPLETED,
                            enrolled_at=now,
                            enrolled_by=admin,
                        )
                    )
            else:
                for prior in range(1, level_number):
                    year_index = active_year_index - (level_number - prior)
                    enrollments.append(
                        Enrollment(
                            student_id=user_id,
                            academic_year_level=year_levels[(years[year_index].pk, prior)],
                            course_offering=None,
                            enrollment_type=Enrollment.Type.NORMAL,
                            status=Enrollment.Status.COMPLETED,
                            enrolled_at=now,
                            enrolled_by=admin,
                        )
                    )
                enrollments.append(
                    Enrollment(
                        student_id=user_id,
                        academic_year_level=year_levels[(years[active_year_index].pk, level_number)],
                        course_offering=None,
                        enrollment_type=Enrollment.Type.NORMAL,
                        status=Enrollment.Status.ACTIVE,
                        enrolled_at=now,
                        enrolled_by=admin,
                    )
                )
            if len(enrollments) >= options["batch_size"]:
                Enrollment.objects.bulk_create(enrollments, batch_size=options["batch_size"])
                enrollments = []
        if enrollments:
            Enrollment.objects.bulk_create(enrollments, batch_size=options["batch_size"])
        self.stdout.write("created enrollments")

        # A bounded history: every fifth active student gets one grade and two
        # lesson-progress rows. This keeps table sizes realistic without making
        # the seed itself the slowest part of the load test.
        offerings_by_level = {1: [], 2: [], 3: []}
        for offering in offerings:
            if offering.academic_year_level.academic_year_id == years[active_year_index].pk:
                offerings_by_level[offering.course.level.ordering].append(offering)
        quizzes_by_offering = {}
        for quiz in quizzes:
            if quiz.quiz_type_id == weekly_type.pk:
                quizzes_by_offering.setdefault(quiz.course_offering_id, []).append(quiz)
        questions_by_quiz = {}
        for question in questions:
            questions_by_quiz.setdefault(question.quiz_id, []).append(question)
        lessons_by_offering = {}
        for lesson in lessons:
            if lesson.course_offering.academic_year_level.academic_year_id == years[active_year_index].pk:
                lessons_by_offering.setdefault(lesson.course_offering_id, []).append(lesson)

        grades = []
        submissions = []
        progress = []
        for position, (user_id, _username) in enumerate(students):
            index = position + 1
            if index % 4 == 0 or index % 5 != 0:
                continue
            level_number = 1 + (index % 3)
            offering_list = offerings_by_level[level_number]
            offering = offering_list[index % len(offering_list)]
            quiz_list = quizzes_by_offering.get(offering.pk, [])
            if not quiz_list:
                continue
            quiz = quiz_list[index % len(quiz_list)]
            quiz_questions = questions_by_quiz.get(quiz.pk, [])
            if not quiz_questions:
                continue
            grades.append(
                Grade(
                    user_id=user_id,
                    quiz=quiz,
                    total_grade=len(quiz_questions),
                    submitted_at=now,
                )
            )
            for question in quiz_questions:
                submissions.append(
                    Submission(
                        user_id=user_id,
                        question=question,
                        submitted_answer="A",
                        grade=question.grade,
                        is_graded=True,
                    )
                )
            progress_lessons = lessons_by_offering.get(offering.pk, [])[:2]
            for lesson in progress_lessons:
                for part in ("p1", "p2"):
                    progress.append(
                        LectureProgress(
                            student_id=user_id,
                            lesson=lesson,
                            part_id=part,
                            merged_ranges=[[0, 600]],
                            unique_seconds=600,
                            last_position_seconds=600,
                            percent=100,
                            completed_at=now,
                            activity_tracking_started_at=now,
                            edge_slack_remaining_seconds=Decimal("60.00"),
                        )
                    )
            if len(grades) >= options["batch_size"]:
                Grade.objects.bulk_create(grades, batch_size=options["batch_size"])
                grades = []
            if len(submissions) >= options["batch_size"] * 4:
                Submission.objects.bulk_create(submissions, batch_size=options["batch_size"])
                submissions = []
            if len(progress) >= options["batch_size"]:
                LectureProgress.objects.bulk_create(progress, batch_size=options["batch_size"])
                progress = []
        if grades:
            Grade.objects.bulk_create(grades, batch_size=options["batch_size"])
        if submissions:
            Submission.objects.bulk_create(submissions, batch_size=options["batch_size"])
        if progress:
            LectureProgress.objects.bulk_create(progress, batch_size=options["batch_size"])
        self.stdout.write("created grades, submissions and progress")

        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE %s SET seeded_at = now() WHERE token = %%s" % MARKER_TABLE,
                [MARKER_TOKEN],
            )

        samples = {}
        for level_number in (1, 2, 3):
            offering = offerings_by_level[level_number][0]
            quiz = quizzes_by_offering[offering.pk][0]
            lesson = lessons_by_offering[offering.pk][0]
            samples[str(level_number)] = {
                "offering_id": offering.pk,
                "quiz_id": quiz.pk,
                "lesson_id": lesson.pk,
                "file_index": 0,
            }

        payload = {
            "password": options["password"],
            "admin": {"username": admin.username},
            "staff": {"username": staff.username},
            "samples": samples,
            "students": [
                {
                    "username": username,
                    "level": 3 if (position + 1) % 4 == 0 else 1 + ((position + 1) % 3),
                    "graduate": (position + 1) % 4 == 0,
                }
                for position, (_user_id, username) in enumerate(students)
            ],
        }
        output = Path(options["output"])
        if not output.is_absolute():
            output = Path(settings.BASE_DIR) / output
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        temporary.replace(output)
        self.stdout.write("wrote %s" % output)

    def handle(self, *args, **options):
        self._already_seeded = False
        self._guard(options)
        if options["check"]:
            if self._already_seeded:
                self.stdout.write("Guard check passed; this marked database already contains a seed.")
            else:
                self.stdout.write("Guard check passed; no data was written.")
            return
        with transaction.atomic():
            if options["reset"]:
                self.stdout.write("Truncating marked load-test application tables...")
                self._reset()
            self._seed(options)
        self.stdout.write(self.style.SUCCESS("Load-test seed complete."))
