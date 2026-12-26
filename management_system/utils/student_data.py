"""Bounded, authorization-aware data functions shared by student clients."""

from __future__ import annotations

import random
from datetime import date, datetime

from django.core.paginator import Page, Paginator
from django.db.models import Count, DateTimeField, Exists, F, OuterRef, Prefetch, Q, QuerySet, Subquery, Window
from django.db.models.functions import Coalesce, RowNumber
from django.utils.timezone import localdate, now

from ..academic_access import (
    active_year_published_offerings_for_user,
    accessible_offerings,
    offering_access_annotations,
    offering_access_kind,
    user_can_write_offering_activity,
)
from ..models import (
    AcademicHoliday,
    AcademicYearLevel,
    AcademicYearLevelMeeting,
    AttendanceRecord,
    CourseOffering,
    Enrollment,
    Grade,
    LectureProgress,
    LectureWatchSession,
    Lesson,
    PublicationStatus,
    Question,
    Quiz,
    QuizAnswerSnapshot,
    QuizStudentOpening,
    StudentNotification,
    Submission,
    User,
)
from .attendance import (
    awarded_live_attendance_keys,
    fully_scanned_attendance_day,
    pair_attendance_records,
)
from .helpers import iter_lesson_links, parse_lesson_links, user_has_management_role
from .lesson_access import lesson_available_filter
from .progress_merge import unique_seconds
from .quiz_access import (
    answers_releasable,
    management_quiz_status,
    quiz_attempt_status_from,
)
from .timezones import ensure_aware

from ..quiz_attempts import reconcile_snapshots
from .. import content_cache



PAGE_SIZE = 20
PROGRESS_LESSON_BATCH_SIZE = 100


def page_metadata(page_obj: Page, page_size: int = PAGE_SIZE) -> dict[str, int | bool]:
    return {
        "page": page_obj.number,
        "page_size": page_size,
        "pages": page_obj.paginator.num_pages,
        "total": page_obj.paginator.count,
        "has_next": page_obj.has_next(),
        "has_previous": page_obj.has_previous(),
    }


def _nested_page_metadata(page: int, has_next: bool) -> dict[str, int | bool | None]:
    return {
        "page": page,
        "page_size": PAGE_SIZE,
        "has_next": has_next,
        "has_previous": page > 1,
        "next_page": page + 1 if has_next else None,
        "previous_page": page - 1 if page > 1 else None,
    }


def student_offerings_queryset(user: User) -> QuerySet:
    """Return readable offerings and their labels; callers paginate the queryset."""
    if getattr(getattr(user, "role", None), "role", None) in {"admin", "staff"}:
        offerings = active_year_published_offerings_for_user(user)
    else:
        offerings = accessible_offerings(user)
    return offerings.select_related(
        "course", "academic_year_level__academic_year", "academic_year_level__level"
    ).order_by(
        "-academic_year_level__academic_year__ordering",
        "academic_year_level__level__ordering",
        "course__name",
        "pk",
    )


def _can_read_offering(user: User, offering_id: int) -> bool:
    return student_offerings_queryset(user).filter(pk=offering_id).exists()


def _media_data(link: dict, index: int) -> dict:
    file_type = link.get("file_type") or link.get("type") or ""
    return {
        "index": index,
        "type": file_type,
        "part_id": str(link.get("part_id") or ""),
        "name": link.get("name") or link.get("title") or "",
        "streamable": file_type in {"video", "audio"} and bool(link.get("id")),
        "downloadable": file_type == "audio",
        "readable": file_type == "book" and bool(link.get("id")),
    }


def _lesson_data(lesson: Lesson) -> dict:
    return {
        "id": lesson.pk,
        "name": lesson.name,
        "description": lesson.description or "",
        "status": lesson.status,
        "opening_at": lesson.opening_date.isoformat() if lesson.opening_date else None,
        "updated_at": lesson.updated_date.isoformat() if hasattr(lesson, "updated_date") else None,
        "media": [_media_data(link, index) for index, link in iter_lesson_links(lesson.links)],
    }


def _quiz_summary(quiz: Quiz) -> dict:
    quiz_type = quiz.quiz_type
    return {
        "id": quiz.pk,
        "name": quiz.name,
        "status": quiz.status,
        "quiz_type": quiz_type.code if quiz_type else None,
        "quiz_type_name": quiz_type.name_en if quiz_type else "",
        "opening_at": quiz.opening_date.isoformat() if quiz.opening_date else None,
        "closing_at": quiz.closing_date.isoformat() if quiz.closing_date else None,
        "duration_minutes": quiz.duration_minutes,
        "total_grade": quiz.total_grade,
    }


def _localized_quiz_summary(quiz: Quiz, language: str) -> dict:
    result = _quiz_summary(quiz)
    if quiz.quiz_type:
        result["quiz_type_name"] = quiz.quiz_type.name_ar if language == "ar" else quiz.quiz_type.name_en
    return result


def _offering_data(
    offering,
    language: str,
    include_content: bool = True,
    *,
    lessons_page: int = 1,
    quizzes_page: int = 1,
    management_preview: bool = False,
) -> dict:
    year = offering.academic_year_level.academic_year
    level = offering.academic_year_level.level
    result = {
        "id": offering.pk,
        "course": {
            "id": offering.course_id,
            "name": offering.course.name,
            "description": offering.course.description or "",
        },
        "academic_year": {"id": year.pk, "name": year.name, "is_active": year.is_active},
        "level": {
            "id": level.pk,
            "ordering": level.ordering,
            "name": level.name_ar if language == "ar" else level.name_en,
        },
        "access_kind": offering_access_kind(
            offering, management_preview=management_preview
        ),
        "instructor": offering.instructor or "",
    }
    if include_content:
        lessons = getattr(offering, "published_lessons", None)
        quizzes = getattr(offering, "published_quizzes", None)
        if lessons is None:
            offset = (lessons_page - 1) * PAGE_SIZE
            lessons = list(Lesson.objects.filter(
                course_offering=offering,
                status=PublicationStatus.PUBLISHED,
            ).filter(lesson_available_filter()).order_by("created_date", "pk")[offset:offset + PAGE_SIZE + 1])
        if quizzes is None:
            offset = (quizzes_page - 1) * PAGE_SIZE
            quizzes = list(Quiz.objects.filter(
                course_offering=offering, status=PublicationStatus.PUBLISHED
            ).select_related("quiz_type").order_by("opening_date", "pk")[offset:offset + PAGE_SIZE + 1])
        lesson_has_next = len(lessons) > PAGE_SIZE
        quiz_has_next = len(quizzes) > PAGE_SIZE
        result["lessons"] = [_lesson_data(lesson) for lesson in lessons[:PAGE_SIZE]]
        result["quizzes"] = [_localized_quiz_summary(quiz, language) for quiz in quizzes[:PAGE_SIZE]]
        result["lessons_pagination"] = _nested_page_metadata(lessons_page, lesson_has_next)
        result["quizzes_pagination"] = _nested_page_metadata(quizzes_page, quiz_has_next)
    return result


def _student_offerings_with_content(
    user: User,
    *,
    lessons_page: int = 1,
    quizzes_page: int = 1,
) -> QuerySet:
    lesson_offset = (lessons_page - 1) * PAGE_SIZE
    lesson_queryset = Lesson.objects.filter(
        status=PublicationStatus.PUBLISHED,
    ).filter(lesson_available_filter()).annotate(
        mobile_row=Window(
            expression=RowNumber(),
            partition_by=[F("course_offering_id")],
            order_by=[F("created_date").asc(), F("pk").asc()],
        )
    ).filter(
        mobile_row__gt=lesson_offset,
        mobile_row__lte=lesson_offset + PAGE_SIZE + 1,
    ).only(
        "id", "name", "description", "links", "course_offering_id", "status", "opening_date", "updated_date"
    ).order_by("course_offering_id", "created_date", "pk")
    quiz_offset = (quizzes_page - 1) * PAGE_SIZE
    quiz_queryset = Quiz.objects.filter(status=PublicationStatus.PUBLISHED).select_related("quiz_type").annotate(
        mobile_row=Window(
            expression=RowNumber(),
            partition_by=[F("course_offering_id")],
            order_by=[F("opening_date").asc(), F("pk").asc()],
        )
    ).filter(
        mobile_row__gt=quiz_offset,
        mobile_row__lte=quiz_offset + PAGE_SIZE + 1,
    ).only(
        "id", "name", "quiz_type_id", "course_offering_id", "status", "opening_date", "closing_date", "duration_minutes", "total_grade",
        "quiz_type__code", "quiz_type__name_en", "quiz_type__name_ar",
    ).order_by("course_offering_id", "opening_date", "pk")
    return student_offerings_queryset(user).annotate(
        **offering_access_annotations(user)
    ).prefetch_related(
        Prefetch("lessons", queryset=lesson_queryset, to_attr="published_lessons"),
        Prefetch("quizzes", queryset=quiz_queryset, to_attr="published_quizzes"),
    )


def student_courses_data(
    user: User,
    language: str,
    page: int = 1,
    lessons_page: int = 1,
    quizzes_page: int = 1,
) -> tuple[Page, list[dict]]:
    page_obj = Paginator(
        _student_offerings_with_content(
            user,
            lessons_page=lessons_page,
            quizzes_page=quizzes_page,
        ),
        PAGE_SIZE,
    ).get_page(page)
    items = [
        _offering_data(
            offering,
            language,
            lessons_page=lessons_page,
            quizzes_page=quizzes_page,
            management_preview=user_has_management_role(user),
        )
        for offering in page_obj.object_list
    ]
    return page_obj, items


def student_course_data(
    user: User,
    offering_id: int,
    language: str,
    lessons_page: int = 1,
    quizzes_page: int = 1,
) -> dict | None:
    offering = _student_offerings_with_content(
        user,
        lessons_page=lessons_page,
        quizzes_page=quizzes_page,
    ).filter(pk=offering_id).first()
    return _offering_data(
        offering,
        language,
        lessons_page=lessons_page,
        quizzes_page=quizzes_page,
        management_preview=user_has_management_role(user),
    ) if offering else None


def _authorized_lesson(user: User, offering_id: int, lesson_id: int) -> Lesson | None:
    if not _can_read_offering(user, offering_id):
        return None
    return Lesson.objects.filter(
        pk=lesson_id,
        course_offering_id=offering_id,
        status=PublicationStatus.PUBLISHED,
    ).filter(lesson_available_filter()).select_related(
        "course_offering__course",
        "course_offering__academic_year_level__academic_year",
        "course_offering__academic_year_level__level",
    ).first()


def student_lesson_data(user: User, offering_id: int, lesson_id: int) -> dict | None:
    lesson = _authorized_lesson(user, offering_id, lesson_id)
    return _lesson_data(lesson) if lesson else None


def _question_payload(question: Question, mode: str) -> dict:
    config = question.get_config()
    payload = {
        "id": question.pk,
        "title": question.title,
        "type": question.question_type,
        "grade": question.grade,
        "choices": (
            [] if question.question_type in Question.STRUCTURED_QUESTION_TYPES
            else question.get_choices_list()
        ),
        "config": {},
        "removed": question.removed_at is not None,
    }
    if question.question_type == "order_events":
        payload["items"] = [] if mode == "closed_unsolved" else list(config.get("items", []))
        if mode == "exam":
            random.shuffle(payload["items"])
    elif question.question_type == "match_related":
        pairs = config.get("pairs", [])
        payload["pairs"] = [{"left": pair.get("left", "")} for pair in pairs]
        if mode == "exam":
            payload["right_options"] = [pair.get("right", "") for pair in pairs]
            random.shuffle(payload["right_options"])
    return payload


def _submitted_question_payload(
    question: Question,
    submission: Submission | None,
    quiz_grade: Grade | None,
    *,
    show_answers: bool = False,
) -> dict:
    payload = _question_payload(question, "view")
    payload.update({
        "submitted_answer": (
            question.get_submitted_answer_payload(submission.submitted_answer)
            if submission is not None
            else None
        ),
        "grade_awarded": submission.grade if submission is not None and submission.is_graded else None,
        "is_graded": bool(submission is not None and submission.is_graded),
    })
    if show_answers and quiz_grade is not None and (question.auto_grade or question.question_type in Question.STRUCTURED_QUESTION_TYPES):
        payload["correct_answer"] = question.get_correct_answer_payload()
    return payload


def _quiz_mode(
    quiz: Quiz,
    grade: Grade | None,
    opening: QuizStudentOpening | Quiz,
    can_write: bool,
    snapshot: QuizAnswerSnapshot | None = None,
    current_time: datetime | None = None,
) -> str:
    """Mobile-facing wrapper around the canonical window and attempt rule."""
    published_write = bool(can_write and quiz.status == PublicationStatus.PUBLISHED)
    mode, _grade = quiz_attempt_status_from(
        quiz,
        grade,
        opening,
        current_time or now(),
        published_write,
        snapshot,
    )
    return mode


def student_quiz_data(
    user: User,
    offering_id: int,
    quiz_id: int,
    language: str,
) -> dict | None:
    if not _can_read_offering(user, offering_id):
        return None
    quiz = Quiz.objects.filter(
        pk=quiz_id,
        course_offering_id=offering_id,
        status=PublicationStatus.PUBLISHED,
    ).select_related(
        "course_offering__academic_year_level__academic_year",
        "course_offering__academic_year_level__level",
        "quiz_type",
    ).first()
    if quiz is None:
        return None
    grade = Grade.objects.filter(user=user, quiz=quiz).first()
    snapshot = QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user).first()
    current = now()
    if snapshot is not None and snapshot.deadline_at <= current and grade is None:

        reconcile_snapshots(quiz.pk, user_id=user.pk)
        grade = Grade.objects.filter(user=user, quiz=quiz).first()
        snapshot = None
    opening = QuizStudentOpening.objects.filter(quiz=quiz, student=user).first() or quiz
    can_write = not grade and user_can_write_offering_activity(
        user, quiz.course_offering, allow_management=True
    )
    mode = _quiz_mode(quiz, grade, opening, can_write, snapshot, current)
    # Solved students always receive the answer key. Unsolved students receive
    # it only after the quiz window closes and the institute releases it.
    show_answers = answers_releasable(
        grade,
        mode=mode,
        window_closed=ensure_aware(opening.closing_date) <= current,
    )
    submitted = {}
    if grade:
        submitted = {
            row.question_id: row
            for row in Submission.objects.filter(user=user, question__quiz=quiz).select_related("question")
        }
    question_filter = Q(removed_at__isnull=True)
    if submitted:
        question_filter |= Q(pk__in=submitted)
    questions = (
        list(Question.objects.filter(quiz=quiz).filter(question_filter).order_by("pk"))
        if grade or mode == "exam" or show_answers
        else []
    )
    if grade:
        question_data = [_submitted_question_payload(question, submitted.get(question.pk), grade, show_answers=show_answers) for question in questions]
    elif show_answers:
        question_data = []
        for question in questions:
            payload = _question_payload(question, "view")
            payload.update({
                "submitted_answer": None,
                "is_graded": False,
                "correct_answer": question.correct_answer,
                "answer_payload": question.get_correct_answer_payload(),
            })
            question_data.append(payload)
    else:
        question_data = [_question_payload(question, mode) for question in questions]
    return {
        "quiz": _localized_quiz_summary(quiz, language),
        "mode": mode,
        "grade": grade.total_grade if grade else None,
        "effective_opening_at": opening.opening_date.isoformat(),
        "effective_closing_at": opening.closing_date.isoformat(),
        "attempt_deadline_at": snapshot.deadline_at.isoformat() if snapshot else None,
        "snapshot": {
            "answers": snapshot.answers if snapshot and mode == "exam" else {},
            "revision": snapshot.revision if snapshot and mode == "exam" else 0,
            "deadline_at": snapshot.deadline_at.isoformat() if snapshot and mode == "exam" else None,
        },
        "server_time": now().isoformat(),
        "answers_released": show_answers,
        "questions": question_data,
    }


def _student_course_quiz_rows(
    user: User,
    offering_id: int,
    *,
    limit: int | None = None,
    offset: int = 0,
    include_drafts: bool = False,
) -> list[dict]:
    quiz_queryset = Quiz.objects.filter(course_offering_id=offering_id)
    if not include_drafts:
        quiz_queryset = quiz_queryset.filter(status=PublicationStatus.PUBLISHED)
    quiz_queryset = quiz_queryset.select_related(
        "course_offering__academic_year_level__academic_year",
        "course_offering__academic_year_level__level",
    ).order_by("opening_date", "pk")
    if limit is not None:
        start = max(0, offset)
        quiz_queryset = quiz_queryset[start:start + max(0, limit)]
    elif offset:
        quiz_queryset = quiz_queryset[max(0, offset):]
    quizzes = list(quiz_queryset)
    is_management = include_drafts or bool(
        user.is_authenticated and getattr(getattr(user, "role", None), "role", None) in {"admin", "staff"}
    )
    current = now()
    if is_management:
        return [
            {
                "quiz": quiz,
                "id": quiz.pk,
                "status": management_quiz_status(quiz, current),
                "grade": None,
            }
            for quiz in quizzes
        ]
    grades = {
        row.quiz_id: row
        for row in Grade.objects.filter(
            user=user, quiz_id__in=[quiz.pk for quiz in quizzes]
        ).only("quiz_id", "total_grade")
    }
    openings = {
        row.quiz_id: row
        for row in QuizStudentOpening.objects.filter(
            student=user, quiz_id__in=[quiz.pk for quiz in quizzes]
        ).only("quiz_id", "opening_date", "closing_date")
    }
    # Only the server deadline is read here; do not load large answer payloads.
    snapshots = {
        row.quiz_id: row
        for row in QuizAnswerSnapshot.objects.filter(
            user=user,
            quiz_id__in=[quiz.pk for quiz in quizzes],
        ).only("quiz_id", "deadline_at")
    }
    can_write = (
        user_can_write_offering_activity(
            user, quizzes[0].course_offering, allow_management=True
        )
        if quizzes and len(grades) < len(quizzes)
        else False
    )
    result = []
    for quiz in quizzes:
        opening = openings.get(quiz.pk) or quiz
        grade = grades.get(quiz.pk)
        mode = _quiz_mode(
            quiz,
            grade,
            opening,
            can_write,
            snapshots.get(quiz.pk),
            current,
        )
        result.append({"quiz": quiz, "id": quiz.pk, "status": mode, "grade": grade})
    return result


def student_course_quiz_data(
    user: User,
    offering: CourseOffering,
    *,
    limit: int | None = None,
    offset: int = 0,
    include_drafts: bool = False,
) -> list[dict]:
    """Return quiz state for a course offering authorized by the caller."""
    return _student_course_quiz_rows(
        user,
        offering.pk,
        limit=limit,
        offset=offset,
        include_drafts=include_drafts,
    )


def student_quiz_statuses(user: User, offering_id: int) -> list[dict] | None:
    if not _can_read_offering(user, offering_id):
        return None
    rows = _student_course_quiz_rows(user, offering_id)
    return [{"id": row["id"], "status": row["status"]} for row in rows]


def student_profile_data(user: User) -> dict:
    role = getattr(getattr(user, "role", None), "role", None)
    return {
        "id": user.pk,
        "username": user.username,
        "role": role,
        "academic_activity_writable": Enrollment.objects.filter(
            student=user,
            status=Enrollment.Status.ACTIVE,
        ).exists(),
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "full_name": user.get_full_name(),
        "phone": user.phone or "",
        "country": user.country or "",
        "city": user.city or "",
        "education_or_job": user.education_or_job or "",
        "service": user.service or "",
        "study_mode": user.study_mode,
        "time_zone": user.time_zone,
        "identity_type": user.identity_type,
        "identity_number": user.identity_number or "",
        "documents": {
            "identity_front": bool(user.identity_front_key),
            "identity_back": bool(user.identity_back_key),
            "payment": bool(user.payment_key),
            "profile_image": bool(user.profile_image_key),
        },
        "qr_available": bool(user.qr_token),
    }


def _calendar_month_keys(starts_on: date, ends_on: date) -> list[str]:
    current = date(starts_on.year, starts_on.month, 1)
    last = date(ends_on.year, ends_on.month, 1)
    months = []
    while current <= last and len(months) < 36:
        months.append(current.strftime("%Y-%m"))
        current = date(
            current.year + (1 if current.month == 12 else 0),
            1 if current.month == 12 else current.month + 1,
            1,
        )
    return months


def student_calendar_data(
    user: User,
    language: str = "en",
    scope_id: int | None = None,
    month: str | None = None,
    *,
    include_management: bool = False,
) -> dict | None:
    """Return one authorized academic scope and one bounded calendar month.

    Scope choices come from this account's normal enrollments, or from all
    academic year-level scopes when ``include_management`` is enabled for an
    authenticated admin/staff reader.
    """
    is_management = include_management and bool(
        user.is_authenticated and getattr(getattr(user, "role", None), "role", None) in {"admin", "staff"}
    )
    if is_management:
        scopes = list(
            AcademicYearLevel.objects.select_related(
                "academic_year",
                "level",
            ).order_by(
                "-academic_year__is_active",
                "-academic_year__ordering",
                "level__ordering",
                "pk",
            )[:50]
        )
    else:
        enrollments = list(
            Enrollment.objects.filter(
                student=user,
                status__in=(Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED),
                enrollment_type=Enrollment.Type.NORMAL,
            ).select_related(
                "academic_year_level__academic_year",
                "academic_year_level__level",
            ).order_by(
                "-academic_year_level__academic_year__is_active",
                "-academic_year_level__academic_year__ordering",
                "-enrolled_at",
                "-pk",
            )
        )
        scopes = [enrollment.academic_year_level for enrollment in enrollments]

    scope_options = [
        {
            "id": item.pk,
            "academic_year": item.academic_year.name,
            "level": item.level.display_name,
            "is_active": item.academic_year.is_active,
        }
        for item in scopes
    ]
    if not scopes:
        return {
            "scope": None,
            "scope_options": [],
            "month": None,
            "available_months": [],
            "year_starts_on": None,
            "year_ends_on": None,
            "meetings": [],
            "holidays": [],
        }

    if scope_id is None:
        scope = next(
            (item for item in scopes if item.academic_year.is_active),
            scopes[0],
        )
    else:
        scope = next((item for item in scopes if item.pk == scope_id), None)
        if scope is None:
            return None

    year = scope.academic_year
    months = _calendar_month_keys(year.starts_on, year.ends_on)
    today_month = localdate().strftime("%Y-%m")
    selected_month = month or (today_month if today_month in months else months[0])
    if selected_month not in months:
        raise ValueError("Calendar month is outside the selected academic year.")
    month_date = date.fromisoformat(f"{selected_month}-01")
    next_month = date(
        month_date.year + (1 if month_date.month == 12 else 0),
        1 if month_date.month == 12 else month_date.month + 1,
        1,
    )
    meetings = AcademicYearLevelMeeting.objects.filter(
        academic_year_level=scope,
        meeting_date__gte=month_date,
        meeting_date__lt=next_month,
    ).select_related("course_offering__course").order_by(
        "meeting_date", "course_offering__course__name", "pk"
    )
    holidays = AcademicHoliday.objects.filter(
        academic_year=year,
        date__gte=month_date,
        date__lt=next_month,
    ).order_by("date", "pk")
    return {
        "scope": {
            "id": scope.pk,
            "academic_year": year.name,
            "level": (
                scope.level.name_ar or scope.level.name_en or str(scope.level.ordering)
                if language == "ar"
                else scope.level.name_en or scope.level.name_ar or str(scope.level.ordering)
            ),
            "level_ordering": scope.level.ordering,
            "meeting_weekdays": scope.meeting_weekdays or [],
        },
        "scope_options": scope_options,
        "month": selected_month,
        "available_months": months,
        "year_starts_on": year.starts_on.isoformat(),
        "year_ends_on": year.ends_on.isoformat(),
        "meetings": [
            {
                "date": row.meeting_date.isoformat(),
                "offering_id": row.course_offering_id,
                "course": row.course_offering.course.name,
            }
            for row in meetings
        ],
        "holidays": [
            {"date": holiday.date.isoformat(), "name": holiday.name}
            for holiday in holidays
        ],
    }


def _load_offering_lesson_parts(offering_ids: list[int]) -> dict[int, list[dict]]:
    """Shared-content loader for the offering lesson-parts cache."""
    lessons = (
        Lesson.objects.filter(
            course_offering_id__in=offering_ids,
            status=PublicationStatus.PUBLISHED,
        )
        .filter(lesson_available_filter())
        .only("id", "course_offering_id", "links")
        .order_by("course_offering_id", "created_date", "pk")
    )
    result = {offering_id: [] for offering_id in offering_ids}
    for lesson in lessons.iterator(chunk_size=500):
        parts = []
        seen = set()
        for link in parse_lesson_links(lesson.links):
            if not isinstance(link, dict) or link.get("file_type") not in {"video", "audio"}:
                continue
            part_id = link.get("part_id")
            if not part_id or part_id in seen:
                continue
            seen.add(part_id)
            parts.append(part_id)
        if parts:
            result[lesson.course_offering_id].append(
                {"lesson_id": lesson.pk, "parts": parts}
            )
    return result


def student_course_progress_data(
    user: User,
    offerings: list,
    *,
    include_unpublished: bool = False,
    lesson_detail_ids: set[int] | None = None,
    include_attendance_metrics: bool = True,
    include_quiz_metrics: bool = True,
) -> dict[int, dict]:
    """Build progress for caller-authorized offerings for HTML and mobile."""
    offering_ids = [offering.pk for offering in offerings]
    progress_by_offering = {
        offering_id: {
            "watch_time_seconds": 0,
            "watch_time_minutes": 0,
            "watch_percent": 0,
            "watched_parts": 0,
            "watchable_parts": 0,
            "attendance_scanned": 0,
            "attendance_total": 0,
            "weekly_taken": 0,
            "weekly_total": 0,
            "weekly_grades": [],
            "final_taken": 0,
            "final_total": 0,
            "final_grades": [],
        }
        for offering_id in offering_ids
    }
    if offering_ids:
        if user.study_mode in {"online", "offline"}:
            detail_ids = lesson_detail_ids or set()
            lesson_progress = {}

            def lesson_metric(offering_id, lesson_id):
                return lesson_progress.setdefault(offering_id, {}).setdefault(
                    lesson_id,
                    {"watched_parts": 0, "watchable_parts": 0, "watch_percent": 0},
                )

            def apply_progress_rows(rows, media_parts):
                for progress in rows:
                    lesson_id = progress["lesson_id"]
                    part_key = (lesson_id, progress["part_id"])
                    offering_id = media_parts.get(part_key)
                    if offering_id is None:
                        continue
                    metric = progress_by_offering[offering_id]
                    percent = max(0, min(int(progress["percent"] or 0), 100))
                    ranges = (
                        progress["merged_ranges"]
                        if isinstance(progress["merged_ranges"], list)
                        else []
                    )
                    seconds = progress["unique_seconds"] or unique_seconds(ranges)
                    metric["watch_time_seconds"] += max(0, seconds)
                    metric["watch_percent"] += percent
                    if percent >= 80:
                        metric["watched_parts"] += 1
                    if lesson_id in detail_ids:
                        detail = lesson_metric(offering_id, lesson_id)
                        detail["watch_percent"] += percent
                        if percent >= 80:
                            detail["watched_parts"] += 1

            if not include_unpublished:
                # Shared content cache: published lesson parts per offering.
                parts_by_offering = content_cache.offering_lesson_parts(
                    offering_ids, _load_offering_lesson_parts, timeout=60
                )
                media_parts = {}
                for offering_id, rows in parts_by_offering.items():
                    if offering_id not in progress_by_offering:
                        continue
                    for row in rows if isinstance(rows, list) else []:
                        if not isinstance(row, dict):
                            continue
                        lesson_id = row.get("lesson_id")
                        parts = row.get("parts")
                        if not lesson_id or not isinstance(parts, list):
                            continue
                        for part_id in parts:
                            part_key = (lesson_id, part_id)
                            if part_key in media_parts:
                                continue
                            media_parts[part_key] = offering_id
                            progress_by_offering[offering_id]["watchable_parts"] += 1
                            if lesson_id in detail_ids:
                                lesson_metric(offering_id, lesson_id)["watchable_parts"] += 1
                if media_parts:
                    progress_rows = LectureProgress.objects.filter(
                        student=user,
                        lesson_id__in={key[0] for key in media_parts},
                    ).values(
                        "lesson_id", "part_id", "merged_ranges", "unique_seconds", "percent"
                    ).iterator(chunk_size=500)
                    apply_progress_rows(progress_rows, media_parts)
            else:
                lesson_queryset = Lesson.objects.filter(course_offering_id__in=offering_ids)
                lessons = lesson_queryset.only(
                    "id", "course_offering_id", "links", "created_date"
                ).order_by("course_offering_id", "created_date", "pk")
                lesson_batch = []

                def consume_lesson_batch(batch: list[Lesson]) -> None:
                    media_parts = {}
                    for lesson in batch:
                        for link in parse_lesson_links(lesson.links):
                            if (
                                not isinstance(link, dict)
                                or link.get("file_type") not in {"video", "audio"}
                            ):
                                continue
                            part_id = link.get("part_id")
                            if not part_id:
                                continue
                            part_key = (lesson.pk, part_id)
                            if part_key in media_parts:
                                continue
                            media_parts[part_key] = lesson.course_offering_id
                            progress_by_offering[lesson.course_offering_id]["watchable_parts"] += 1
                            if lesson.pk in detail_ids:
                                lesson_metric(
                                    lesson.course_offering_id, lesson.pk
                                )["watchable_parts"] += 1
                    if not media_parts:
                        return
                    progress_rows = LectureProgress.objects.filter(
                        student=user,
                        lesson_id__in={lesson.pk for lesson in batch},
                    ).values(
                        "lesson_id", "part_id", "merged_ranges", "unique_seconds", "percent"
                    ).iterator(chunk_size=500)
                    apply_progress_rows(progress_rows, media_parts)

                for lesson in lessons.iterator(chunk_size=PROGRESS_LESSON_BATCH_SIZE):
                    lesson_batch.append(lesson)
                    if len(lesson_batch) == PROGRESS_LESSON_BATCH_SIZE:
                        consume_lesson_batch(lesson_batch)
                        lesson_batch.clear()
                if lesson_batch:
                    consume_lesson_batch(lesson_batch)

            for offering_id, lessons_by_id in lesson_progress.items():
                progress_by_offering[offering_id]["lesson_progress"] = lessons_by_id
                for lesson_metric_row in lessons_by_id.values():
                    if lesson_metric_row["watchable_parts"]:
                        lesson_metric_row["watch_percent"] = round(
                            lesson_metric_row["watch_percent"]
                            / lesson_metric_row["watchable_parts"]
                        )
        for metric in progress_by_offering.values():
            seconds = metric.pop("watch_time_seconds", 0)
            metric["watch_time_minutes"] = int(round(seconds / 60))
            if metric["watchable_parts"]:
                metric["watch_percent"] = round(
                    metric["watch_percent"] / metric["watchable_parts"]
                )

        if include_attendance_metrics:
            meeting_counts = AcademicYearLevelMeeting.objects.filter(
                course_offering_id__in=offering_ids
            ).values("course_offering_id").annotate(total=Count("pk"))
            for row in meeting_counts:
                progress_by_offering[row["course_offering_id"]]["attendance_total"] = row["total"]

        if include_attendance_metrics and user.study_mode != "online":
            starts_on = min(
                offering.academic_year_level.academic_year.starts_on
                for offering in offerings
            )
            ends_on = max(
                offering.academic_year_level.academic_year.ends_on
                for offering in offerings
            )
            attendance_rows = AttendanceRecord.objects.filter(
                student=user,
                course_offering_id__in=offering_ids,
                attendance_date__gte=starts_on,
                attendance_date__lte=ends_on,
            ).values(
                "student_id",
                "course_offering_id",
                "attendance_date",
                "action",
                "source",
                "scanned_at",
            )
            credited_days: dict[int, set] = {
                offering_id: set() for offering_id in offering_ids
            }
            for (_student_id, offering_id, attendance_day), pair in pair_attendance_records(attendance_rows).items():
                if fully_scanned_attendance_day(pair):
                    credited_days[offering_id].add(attendance_day)
            for _student_id, offering_id, attendance_day in awarded_live_attendance_keys(
                student_ids=[user.pk],
                offering_ids=offering_ids,
                starts_on=starts_on,
                ends_on=ends_on,
            ):
                credited_days[offering_id].add(attendance_day)
            for offering_id, credited in credited_days.items():
                progress_by_offering[offering_id]["attendance_scanned"] = len(credited)

        if include_quiz_metrics:
            quiz_queryset = Quiz.objects.filter(course_offering_id__in=offering_ids)
            if not include_unpublished:
                quiz_queryset = quiz_queryset.filter(status=PublicationStatus.PUBLISHED)
            for row in quiz_queryset.values(
                "course_offering_id", "quiz_type__code"
            ).annotate(total=Count("pk")):
                quiz_type = row["quiz_type__code"]
                if quiz_type in {"weekly", "final"}:
                    progress_by_offering[row["course_offering_id"]][f"{quiz_type}_total"] = row["total"]

            grades = Grade.objects.filter(
                user=user,
                quiz__course_offering_id__in=offering_ids,
                quiz__quiz_type__code__in=("weekly", "final"),
            )
            if not include_unpublished:
                grades = grades.filter(quiz__status=PublicationStatus.PUBLISHED)
            grades = grades.select_related("quiz__quiz_type").order_by("quiz__opening_date", "quiz_id")
            for grade in grades:
                quiz_type = grade.quiz.quiz_type
                if not quiz_type or quiz_type.code not in {"weekly", "final"}:
                    continue
                metric = progress_by_offering[grade.quiz.course_offering_id]
                bucket = "weekly" if quiz_type.code == "weekly" else "final"
                metric[f"{bucket}_taken"] += 1
                metric[f"{bucket}_grades"].append({
                    "name": grade.quiz.name,
                    "score": grade.total_grade,
                    "total": grade.quiz.total_grade,
                })

    return progress_by_offering


def student_overview_data(user: User, language: str = "en", page: int = 1) -> dict:
    """Return bounded, own-account study summaries without per-offering queries."""
    course_page = Paginator(
        student_offerings_queryset(user).annotate(
            **offering_access_annotations(user)
        ),
        PAGE_SIZE,
    ).get_page(page)
    offerings = list(course_page.object_list)
    progress_by_offering = student_course_progress_data(
        user,
        offerings,
    )
    course_rows = []
    for offering in offerings:
        progress = progress_by_offering[offering.pk]
        course_rows.append({
            **_offering_data(
                offering,
                language,
                include_content=False,
                management_preview=user_has_management_role(user),
            ),
            "progress": progress,
        })

    recent_grades = [
        {
            "id": grade.pk,
            "quiz_id": grade.quiz_id,
            "quiz": grade.quiz.name,
            "offering_id": grade.quiz.course_offering_id,
            "course": grade.quiz.course_offering.course.name,
            "total_grade": grade.total_grade,
            "max_grade": grade.quiz.total_grade,
            "submitted_at": grade.submitted_at.isoformat(),
        }
        for grade in student_grades_queryset(user).select_related(
            "quiz__course_offering__course"
        )[:5]
    ]
    return {
        "study_mode": user.study_mode,
        "courses": course_rows,
        "courses_pagination": page_metadata(course_page),
        "recent_grades": recent_grades,
    }


def student_progress_data(
    user: User,
    offering_ids: list[int] | None = None,
    page: int = 1,
) -> tuple[Page, list[dict]]:
    offerings = student_offerings_queryset(user)
    if offering_ids:
        offerings = offerings.filter(pk__in=offering_ids)
    rows = LectureProgress.objects.filter(
        student=user,
        lesson__course_offering__in=offerings,
    ).select_related("lesson__course_offering__course").order_by("lesson_id", "part_id")
    page_obj = Paginator(rows, PAGE_SIZE).get_page(page)
    return page_obj, [
        {
            "lesson_id": row.lesson_id,
            "lesson": row.lesson.name,
            "offering_id": row.lesson.course_offering_id,
            "part_id": row.part_id,
            "percent": max(0, min(int(row.percent or 0), 100)),
            "unique_seconds": max(0, int(row.unique_seconds or 0)),
            "completed": row.completed_at is not None,
        }
        for row in page_obj.object_list
    ]


def student_grades_queryset(user: User) -> QuerySet:
    offerings = student_offerings_queryset(user).values("pk")
    return Grade.objects.filter(
        user=user,
        quiz__course_offering_id__in=offerings,
    ).select_related("quiz__course_offering__course", "quiz__quiz_type").order_by("-submitted_at", "-pk")


def student_notifications_queryset(user: User) -> QuerySet:
    """Return the durable notifications visible to one account.

    This is the one visibility rule for web and mobile clients: cancelled
    notifications and notifications scheduled for the future stay hidden.
    """
    return StudentNotification.objects.filter(
        student=user,
        inbox_visible=True,
        inbox_withdrawn_at__isnull=True,
        cancelled_at__isnull=True,
        withdrawn_at__isnull=True,
        scheduled_for__lte=now(),
    )


def unread_notification_count(user: User) -> int:
    return student_notifications_queryset(user).filter(read_at__isnull=True).count()


def localized_notification_text(notification: StudentNotification, language: str) -> tuple[str, str]:
    """Return the stored snapshot text for one language."""
    if language == "ar":
        return notification.title_ar, notification.body_ar
    return notification.title_en, notification.body_en


_STUDENT_NOTIFICATION_FILTERS = {
    "lessons": (StudentNotification.NotificationType.LESSON_PUBLISHED,),
    "quizzes": (
        StudentNotification.NotificationType.QUIZ_OPENING,
        StudentNotification.NotificationType.QUIZ_REMINDER,
    ),
    "announcements": (StudentNotification.NotificationType.ANNOUNCEMENT,),
}


def filtered_student_notifications_queryset(
    user: User,
    *,
    kind: str | None = None,
    unread: bool = False,
) -> QuerySet:
    queryset = student_notifications_queryset(user)
    notification_types = _STUDENT_NOTIFICATION_FILTERS.get(kind)
    if notification_types:
        queryset = queryset.filter(notification_type__in=notification_types)
    if unread:
        queryset = queryset.filter(read_at__isnull=True)
    return queryset


def student_notification_data(
    user: User,
    page: int,
    *,
    kind: str | None = None,
    unread: bool = False,
    total_count: int | None = None,
    unread_count: int | None = None,
) -> tuple[Page, int]:
    """Return one inbox page and the total unread count.

    The new student inbox computes all tab counts once; passing those totals
    removes two redundant COUNT statements from the page request.
    """
    queryset = filtered_student_notifications_queryset(
        user,
        kind=kind,
        unread=unread,
    ).order_by("-created_at", "-pk")
    paginator = Paginator(queryset, PAGE_SIZE)
    if total_count is not None:
        paginator.count = max(0, int(total_count))
    page_obj = paginator.get_page(page)
    if unread_count is None:
        unread_count = unread_notification_count(user)
    return page_obj, unread_count


def student_notification_cursor_page(
    user: User,
    before_created_at: datetime,
    before_id: int,
    *,
    kind: str | None = None,
    unread: bool = False,
) -> tuple[list[StudentNotification], bool]:
    """Return the next stable history page after a notification cursor."""
    queryset = filtered_student_notifications_queryset(
        user,
        kind=kind,
        unread=unread,
    ).filter(
        Q(created_at__lt=before_created_at)
        | Q(created_at=before_created_at, pk__lt=before_id)
    ).select_related("lesson", "quiz").order_by("-created_at", "-pk")
    rows = list(queryset[: PAGE_SIZE + 1])
    return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE


def notification_payload(notification: StudentNotification, language: str) -> dict:
    title, body = localized_notification_text(notification, language)
    return {
        "id": notification.pk,
        "type": notification.notification_type,
        "title": title,
        "body": body,
        "action": (
            {
                "label": notification.action_label,
                "url": notification.action_url,
            }
            if notification.action_url
            else None
        ),
        "navigation": {
            "type": notification.navigation_type,
            "offering_id": notification.offering_id,
            "entity_id": notification.entity_id,
        },
        "scheduled_for": notification.scheduled_for.isoformat(),
        "effective_opening_at": (
            notification.effective_opening_at.isoformat()
            if notification.effective_opening_at else None
        ),
        "effective_closing_at": (
            notification.effective_closing_at.isoformat()
            if notification.effective_closing_at else None
        ),
        "read_at": notification.read_at.isoformat() if notification.read_at else None,
        "created_at": notification.created_at.isoformat(),
    }


def student_next_actions(user: User) -> dict:
    """Canonical next-action card: resume + next quizzes + gaps.

    Bounded (1 resume row, <=5 quizzes); reuses authorized offerings and the
    existing profile-gap signals. No per-row queries beyond the bounded sets.
    """
    readable_offerings = student_offerings_queryset(user).values("pk").order_by()
    latest_activity = Subquery(
        LectureWatchSession.objects.filter(
            student_id=OuterRef("student_id"),
            lesson_id=OuterRef("lesson_id"),
        )
        .order_by("-last_active_at")
        .values("last_active_at")[:1],
        output_field=DateTimeField(),
    )
    resume = (
        LectureProgress.objects.filter(
            student=user,
            last_position_seconds__gt=0,
            lesson__course_offering__in=readable_offerings,
        )
        .select_related("lesson", "lesson__course_offering__course")
        .annotate(last_activity=latest_activity)
        .order_by(F("last_activity").desc(nulls_last=True), "-id")
        .first()
    )
    resume_data = None
    if resume is not None and resume.lesson_id:
        offering = resume.lesson.course_offering
        resume_data = {
            "lesson_id": resume.lesson_id,
            "lesson_name": resume.lesson.name,
            "offering_id": offering.pk if offering else None,
            "course_name": offering.course.name if offering and offering.course_id else "",
            "part_id": resume.part_id,
            "position": resume.last_position_seconds,
            "percent": resume.percent,
        }
    next_quizzes: list[dict] = []
    current = now()
    effective_closing = Coalesce(
        Subquery(
            QuizStudentOpening.objects.filter(
                quiz=OuterRef("pk"), student=user
            ).values("closing_date")[:1],
            output_field=DateTimeField(),
        ),
        F("closing_date"),
    )
    candidates = (
        Quiz.objects.filter(
            course_offering__in=readable_offerings,
            status=PublicationStatus.PUBLISHED,
        )
        .annotate(effective_closing=effective_closing)
        .filter(
            Q(effective_closing__isnull=True)
            | Q(effective_closing__gte=current)
        )
        .exclude(Exists(Grade.objects.filter(quiz_id=OuterRef("pk"), user=user)))
        .select_related("course_offering__course")
        .order_by(F("effective_closing").asc(nulls_last=True), "pk")[:5]
    )
    for quiz in candidates:
        next_quizzes.append({
            "id": quiz.pk,
            "name": quiz.name,
            "offering_id": quiz.course_offering_id,
            "course_name": quiz.course_offering.course.name if quiz.course_offering_id else "",
            "closing_at": quiz.effective_closing.isoformat() if quiz.effective_closing else None,
        })
    gaps: list[str] = []
    for field in ("phone", "city", "education_or_job"):
        if not getattr(user, field, None):
            gaps.append(field)
    for doc_field in ("identity_front_key", "profile_image_key", "payment_key"):
        if not getattr(user, doc_field, None):
            gaps.append(doc_field)
    return {"resume": resume_data, "next_quizzes": next_quizzes, "gaps": gaps}
