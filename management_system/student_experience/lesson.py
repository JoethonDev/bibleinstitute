"""Lesson-page progress and bounded outline presentation data."""

from django.db.models import Q
from django.urls import reverse

from ..course_content import course_navigation
from ..utils.student_data import student_course_quiz_data
from .course import COURSE_CHILD_PAGE_SIZE, build_course_context


def _lesson_siblings(offering, lesson, *, include_drafts: bool):
    """Return the course-wide previous/next lesson and its 1-based position.

    The outline is paged, so neighbours must come from the full ordered set
    (same ``created_date``/``pk`` order as the course page).
    """
    lessons = course_navigation(
        offering, include_drafts=include_drafts
    )["lessons"].order_by("created_date", "pk")
    same_date = Q(created_date=lesson.created_date)
    before = Q(created_date__lt=lesson.created_date) | (
        same_date & Q(pk__lt=lesson.pk)
    )
    after = Q(created_date__gt=lesson.created_date) | (
        same_date & Q(pk__gt=lesson.pk)
    )
    return (
        lessons.filter(before).order_by("-created_date", "-pk").first(),
        lessons.filter(after).order_by("created_date", "pk").first(),
        lessons.filter(before).count(),
        lessons.count(),
    )


def _next_open_quiz(user, offering, course_context, *, management_preview):
    """Return the first ready/exam/upcoming quiz across every outline page."""
    rows = course_context["quiz_rows"]
    next_quiz = next(
        (row for row in rows if row["status"] in {"ready", "exam", "upcoming"}),
        None,
    )
    offset = len(rows)
    while next_quiz is None and offset < course_context["quiz_total"]:
        page_rows = student_course_quiz_data(
            user,
            offering,
            limit=COURSE_CHILD_PAGE_SIZE,
            offset=offset,
            include_drafts=management_preview,
        )
        if not page_rows:
            break
        for row in page_rows:
            row["url"] = reverse("quiz-details", args=[offering.pk, row["id"]])
        next_quiz = next(
            (
                row for row in page_rows
                if row["status"] in {"ready", "exam", "upcoming"}
            ),
            None,
        )
        offset += len(page_rows)
    return next_quiz


def build_lesson_context(
    user,
    offering,
    lesson,
    links: list[dict],
    *,
    management_preview: bool = False,
) -> dict:
    course_context = build_course_context(
        user,
        offering,
        management_preview=management_preview,
        lesson_detail_ids={lesson.pk},
    )
    previous_lesson, next_lesson, preceding_lessons, lesson_total = _lesson_siblings(
        offering, lesson, include_drafts=management_preview
    )
    lesson_progress = course_context["progress"].get("lesson_progress", {}).get(lesson.pk, {
        "watched_parts": 0,
        "watchable_parts": 0,
        "watch_percent": 0,
    })
    lesson_progress = dict(lesson_progress)
    lesson_progress["ring_offset"] = 100 - lesson_progress.get("watch_percent", 0)
    for part in links:
        part["progress_url"] = reverse("progress-heartbeat")

    next_quiz = _next_open_quiz(
        user, offering, course_context, management_preview=management_preview
    )
    return {
        **course_context,
        "offering": offering,
        "offering_id": offering.pk,
        "course": offering.course,
        "lesson": lesson,
        "lesson_id": lesson.pk,
        "links": links,
        "lesson_parts_count": len(links),
        "lesson_position": preceding_lessons + 1,
        "lesson_total": lesson_total,
        "lesson_progress": lesson_progress,
        "next_quiz": next_quiz,
        "previous_lesson": previous_lesson,
        "next_lesson": next_lesson,
        "previous_url": (
            reverse("lesson-details", args=[offering.pk, previous_lesson.pk])
            if previous_lesson else None
        ),
        "next_url": (
            reverse("lesson-details", args=[offering.pk, next_lesson.pk])
            if next_lesson else None
        ),
        "management_preview": management_preview,
    }
