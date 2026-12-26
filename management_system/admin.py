from django.contrib import admin
from django.contrib import messages
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from .live_attendance import finalize_live_attendance_for_session
from .mobile_auth import revoke_user_mobile_access
from .forms import CanonicalUserAdminForm
from .study_mode import apply_study_mode_from_city
from .models import *

# Register your models here.


def _is_admin_user(request):
    user = request.user
    return bool(
        getattr(user, "is_superuser", False)
        or getattr(getattr(user, "role", None), "role", None) == "admin"
    )


class AdminOnlyModelAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return _is_admin_user(request)

    def has_view_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_add_permission(self, request):
        return _is_admin_user(request)

    def has_change_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_delete_permission(self, request, obj=None):
        return _is_admin_user(request)


class UserAdmin(AdminOnlyModelAdmin):
    """Revoke mobile access when direct admin edits invalidate an account."""

    form = CanonicalUserAdminForm

    def has_module_permission(self, request):
        return _is_admin_user(request) and admin.ModelAdmin.has_module_permission(self, request)

    def has_view_permission(self, request, obj=None):
        return _is_admin_user(request) and admin.ModelAdmin.has_view_permission(self, request, obj)

    def has_add_permission(self, request):
        return _is_admin_user(request) and admin.ModelAdmin.has_add_permission(self, request)

    def has_change_permission(self, request, obj=None):
        return _is_admin_user(request) and admin.ModelAdmin.has_change_permission(self, request, obj)

    def has_delete_permission(self, request, obj=None):
        # The workspace erase (archive + typed username) is the only door.
        return False

    def save_model(self, request, obj, form, change):
        original = None
        if change and obj.pk:
            original = User.objects.only(
                "role_id", "application_status", "is_active"
            ).get(pk=obj.pk)
        if not form or "study_mode" not in form.changed_data:
            apply_study_mode_from_city(obj)
        super().save_model(request, obj, form, change)
        if original is not None and (
            original.role_id != obj.role_id
            or original.application_status != obj.application_status
            or original.is_active != obj.is_active
        ):
            revoke_user_mobile_access(obj)


class AcademicContentReadOnlyAdmin(AdminOnlyModelAdmin):
    """Keep direct admin edits away from publication event boundaries."""

    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(User, UserAdmin)
admin.site.register(Role)
admin.site.register(Course)
admin.site.register(
    Lesson,
    AcademicContentReadOnlyAdmin,
)
admin.site.register(
    Quiz,
    AcademicContentReadOnlyAdmin,
)
admin.site.register(Question, AcademicContentReadOnlyAdmin)
admin.site.register(Submission, AcademicContentReadOnlyAdmin)
admin.site.register(Grade, AcademicContentReadOnlyAdmin)


@admin.register(AcademicPayment)
class AcademicPaymentAdmin(AdminOnlyModelAdmin):
    list_display = ["student", "academic_year_level", "uploaded_at"]
    list_filter = ["academic_year_level__academic_year", "academic_year_level__level"]
    search_fields = ["student__username", "student__first_name", "student__last_name", "student__email"]
    readonly_fields = ["uploaded_at", "updated_at"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "student", "academic_year_level__academic_year", "academic_year_level__level"
        )


@admin.register(Level)
class LevelAdmin(AdminOnlyModelAdmin):
    list_display = ["ordering", "name_en", "name_ar", "created_at"]
    list_display_links = ["ordering"]
    search_fields = ["name_en", "name_ar"]
    ordering = ["ordering"]

    def has_delete_permission(self, request, obj=None):
        if obj is None:
            return True
        if obj.courses.exists() or obj.academic_years.exists():
            return False
        return True


@admin.register(AcademicYear)
class AcademicYearAdmin(AdminOnlyModelAdmin):
    list_display = ["name", "levels_display", "starts_on", "ends_on", "ordering", "is_active", "graduation_level"]
    list_filter = ["is_active"]
    search_fields = ["name"]
    ordering = ["-starts_on"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("levels")

    def levels_display(self, obj):
        return obj.level_display()
    levels_display.short_description = _("Levels")


@admin.register(CourseOffering)
class CourseOfferingAdmin(AdminOnlyModelAdmin):
    list_display = ["course", "academic_year_level", "instructor", "status"]
    list_filter = ["status", "academic_year_level"]
    search_fields = ["course__name", "instructor"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "course", "academic_year_level__academic_year", "academic_year_level__level"
        )


@admin.register(Enrollment)
class EnrollmentAdmin(AdminOnlyModelAdmin):
    list_display = [
        "student", "academic_year_level", "course_offering",
        "enrollment_type", "status", "enrolled_at",
    ]
    list_filter = ["enrollment_type", "status"]
    search_fields = ["student__username"]
    raw_id_fields = ["student", "enrolled_by"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "student", "academic_year_level__academic_year", "academic_year_level__level", "course_offering"
        )


@admin.register(OfflineCity)
class OfflineCityAdmin(admin.ModelAdmin):
    list_display = ["name", "is_active"]
    search_fields = ["name"]


@admin.register(AcademicHoliday)
class AcademicHolidayAdmin(AdminOnlyModelAdmin):
    list_display = ["academic_year", "date", "name"]
    list_filter = ["academic_year"]
    search_fields = ["name"]


@admin.register(AttendancePolicy)
class AttendancePolicyAdmin(AdminOnlyModelAdmin):
    list_display = [
        "entrance_deadline", "exit_time", "buffer_minutes", "online_full_days",
        "online_partial_days", "online_partial_value",
        "live_attendance_threshold_percent", "updated_at", "updated_by",
    ]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LiveLectureSchedule)
class LiveLectureScheduleAdmin(AdminOnlyModelAdmin):
    list_display = ["meeting_date", "room", "channel", "meeting", "lesson", "intended_parts"]
    list_filter = ["meeting_date", "room", "channel"]
    search_fields = ["meeting__course_offering__course__name", "lesson__name"]
    readonly_fields = ["meeting_date", "created_at", "updated_at"]
    raw_id_fields = ["meeting", "lesson"]
    list_select_related = [
        "meeting__course_offering__course",
        "meeting__academic_year_level__academic_year",
        "meeting__academic_year_level__level",
        "lesson",
    ]

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj and LiveLectureSession.objects.filter(schedule=obj).exists():
            fields.extend(field.name for field in obj._meta.fields if field.name not in fields)
        return fields

    def has_delete_permission(self, request, obj=None):
        if obj and LiveLectureSession.objects.filter(schedule=obj).exists():
            return False
        return super().has_delete_permission(request, obj)


@admin.register(LiveLectureSession)
class LiveLectureSessionAdmin(AcademicContentReadOnlyAdmin):
    list_display = [
        "recording_session_id", "schedule", "capture_state", "live_state",
        "processing_state", "actual_stop_utc", "created_at",
    ]
    search_fields = ["recording_session_id", "capture_run_id"]
    list_filter = ["capture_state", "live_state", "processing_state"]
    list_select_related = [
        "schedule__meeting__course_offering__course",
        "schedule__meeting__academic_year_level__academic_year",
        "schedule__meeting__academic_year_level__level",
    ]
    actions = ["reevaluate_live_attendance"]

    @admin.action(description=_("Re-evaluate live attendance for selected sessions"))
    def reevaluate_live_attendance(self, request, queryset):
        total = queryset.count()
        stopped = queryset.filter(
            capture_state=LiveLectureSession.CaptureState.STOPPED
        )
        stopped_count = stopped.count()
        updated = 0
        awarded = 0
        session_ids = stopped.order_by("pk").values_list("pk", flat=True)
        for session_id in session_ids.iterator(chunk_size=200):
            result = finalize_live_attendance_for_session(session_id)
            updated += result["updated"]
            awarded += result["awarded"]
        self.message_user(
            request,
            _(
                "Re-evaluated %(stopped)d stopped session(s): %(updated)d evidence "
                "record(s) updated, %(awarded)d newly awarded; skipped %(skipped)d "
                "non-stopped session(s)."
            ) % {
                "stopped": stopped_count,
                "updated": updated,
                "awarded": awarded,
                "skipped": total - stopped_count,
            },
        )


@admin.register(LiveLectureFragment)
class LiveLectureFragmentAdmin(AcademicContentReadOnlyAdmin):
    list_display = ["session", "sequence", "generation", "duration_ms", "size_bytes", "created_at"]
    list_filter = ["video_origin", "audio_origin", "discontinuity"]
    search_fields = ["session__recording_session_id", "sha256"]
    list_select_related = ["session"]


@admin.register(LiveLectureSourceRequest)
class LiveLectureSourceRequestAdmin(AcademicContentReadOnlyAdmin):
    list_display = ["session", "revision", "request_id", "source_kind", "state", "created_at", "resolved_at"]
    list_filter = ["source_kind", "state", "reason"]
    search_fields = ["session__recording_session_id", "request_id", "received_sha256"]
    list_select_related = ["session"]


@admin.register(LiveLectureProcessingJob)
class LiveLectureProcessingJobAdmin(AcademicContentReadOnlyAdmin):
    list_display = ["session", "revision", "state", "stage", "progress_percent", "error_code", "updated_at"]
    list_filter = ["state", "stage", "timing_version"]
    search_fields = ["session__recording_session_id", "job_id", "error_code", "owner_id"]
    list_select_related = ["session", "lesson"]
    readonly_fields = [
        "job_id", "session", "revision", "lesson", "part_ids", "source_path",
        "source_size_bytes", "source_sha256", "state", "stage", "progress_percent",
        "timing_version", "timing_source_sha256", "timing_report", "review_evidence",
        "error_code", "r2_verified_receipt", "academic_backup_receipt", "publication_receipt",
        "owner_id", "heartbeat_at", "attempt_count", "backup_dispatched_at",
        "created_at", "updated_at", "reviewed_at", "reviewed_by",
    ]
    actions = [
        "queue_reviewed_live_processing",
        "retry_failed_live_processing",
        "retry_selected_live_media_jobs",
        "retry_live_academic_backup_and_publication",
    ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description=_("Queue selected live lecture after timing review"))
    def queue_reviewed_live_processing(self, request, queryset):
        from .live_processing import LiveProcessingError, queue_live_processing_job

        queued = 0
        for job in queryset.select_related("session"):
            try:
                queued += int(queue_live_processing_job(job.pk, request.user))
            except LiveProcessingError as exc:
                self.message_user(
                    request,
                    _("%(session)s was not queued: %(reason)s") % {
                        "session": job.session.recording_session_id,
                        "reason": exc.code,
                    },
                    level=messages.ERROR,
                )
        if queued:
            self.message_user(request, _("Queued %(count)d reviewed live lecture(s).") % {"count": queued})

    @admin.action(description=_("Retry failed live source processing"))
    def retry_failed_live_processing(self, request, queryset):
        from .live_processing import LiveProcessingError, retry_failed_live_processing_job

        queued = 0
        for job in queryset.select_related("session"):
            try:
                queued += int(retry_failed_live_processing_job(job.pk, request.user))
            except LiveProcessingError as exc:
                self.message_user(
                    request,
                    _("%(session)s was not retried: %(reason)s") % {
                        "session": job.session.recording_session_id,
                        "reason": exc.code,
                    },
                    level=messages.ERROR,
                )
        if queued:
            self.message_user(request, _("Queued %(count)d failed live source retry/retries.") % {"count": queued})

    @admin.action(description=_("Retry failed media jobs for selected live lectures"))
    def retry_selected_live_media_jobs(self, request, queryset):
        from .live_processing import retry_live_media_job

        retried = 0
        for parent in queryset.prefetch_related("media_jobs"):
            for child in parent.media_jobs.all():
                retried += int(retry_live_media_job(child.pk))
        if retried:
            self.message_user(request, _("Queued %(count)d live media retry/retries.") % {"count": retried})

    @admin.action(description=_("Retry live academic backup and publication"))
    def retry_live_academic_backup_and_publication(self, request, queryset):
        from .live_processing import schedule_live_backup_and_publication

        queued = 0
        for job in queryset.select_related("session"):
            if job.state == LiveLectureProcessingJob.State.PUBLISHED and job.publication_receipt:
                continue
            if schedule_live_backup_and_publication(job.pk, force=True):
                queued += 1
            elif not job.r2_verified_receipt:
                self.message_user(
                    request,
                    _("%(session)s has no verified R2 receipt.") % {
                        "session": job.session.recording_session_id,
                    },
                    level=messages.ERROR,
                )
        if queued:
            self.message_user(request, _("Queued %(count)d live backup/publication retry/retries.") % {"count": queued})


@admin.register(LiveViewingSession)
class LiveViewingSessionAdmin(AcademicContentReadOnlyAdmin):
    list_display = ["student", "lecture_session", "last_heartbeat", "expires_at", "ended_at"]
    search_fields = ["student__username", "session_id", "lecture_session__recording_session_id"]
    list_filter = ["ended_at"]
    list_select_related = ["student", "lecture_session"]


@admin.register(LiveLectureAttendanceEvidence)
class LiveLectureAttendanceEvidenceAdmin(AcademicContentReadOnlyAdmin):
    list_display = [
        "student", "lecture_session", "unique_watched_ms", "eligible_watched_ms",
        "eligible_duration_ms", "attendance_percent", "threshold_percent",
        "status", "outcome_reason", "awarded_at", "evaluated_at", "updated_at",
    ]
    search_fields = ["student__username", "lecture_session__recording_session_id"]
    list_filter = ["status"]
    list_select_related = ["student", "lecture_session"]


@admin.register(LiveLecturePlatformOutage)
class LiveLecturePlatformOutageAdmin(AdminOnlyModelAdmin):
    list_display = ["session", "start_ms", "end_ms", "source", "confirmed_by", "confirmed_at", "note"]
    search_fields = ["session__recording_session_id", "note"]
    list_filter = ["source"]
    list_select_related = ["session", "confirmed_by"]
    readonly_fields = ["source", "confirmed_by", "confirmed_at"]

    def save_model(self, request, obj, form, change):
        if obj.confirmed_at is None:
            obj.confirmed_at = timezone.now()
        if obj.confirmed_by_id is None:
            obj.confirmed_by = request.user
        super().save_model(request, obj, form, change)
        self._finalize_stopped_outage_sessions([obj.session_id])

    def delete_model(self, request, obj):
        session_id = obj.session_id
        super().delete_model(request, obj)
        self._finalize_stopped_outage_sessions([session_id])

    def delete_queryset(self, request, queryset):
        session_ids = list(
            queryset.order_by().values_list("session_id", flat=True).distinct()
        )
        super().delete_queryset(request, queryset)
        self._finalize_stopped_outage_sessions(session_ids)

    def _finalize_stopped_outage_sessions(self, session_ids):
        stopped_ids = (
            LiveLectureSession.objects.filter(
                pk__in=session_ids,
                capture_state=LiveLectureSession.CaptureState.STOPPED,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for session_id in stopped_ids:
            finalize_live_attendance_for_session(session_id, revoke_awarded=True)


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(AdminOnlyModelAdmin):
    list_display = ["student", "course_offering", "attendance_date", "action", "source", "scanned_at", "scanned_by"]
    list_filter = ["action", "source", "course_offering"]
    search_fields = ["student__username"]
    raw_id_fields = ["student", "scanned_by"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "student", "course_offering__academic_year_level__academic_year",
            "course_offering__academic_year_level__level", "course_offering__course", "scanned_by"
        )


@admin.register(ViewingSession)
class ViewingSessionAdmin(admin.ModelAdmin):
    list_display = ["student", "lesson", "part_id", "session_id", "expires_at"]
    raw_id_fields = ["student"]


@admin.register(LectureProgress)
class LectureProgressAdmin(admin.ModelAdmin):
    list_display = ["student", "lesson", "part_id", "unique_seconds", "percent", "completed_at"]
    list_filter = ["lesson"]
    raw_id_fields = ["student"]


@admin.register(LectureProgressEvent)
class LectureProgressEventAdmin(admin.ModelAdmin):
    list_display = ["student", "lesson", "part_id", "event_type", "occurred_at", "percent"]
    list_filter = ["event_type"]
    date_hierarchy = "occurred_at"
    raw_id_fields = ["student", "lesson", "viewing_session"]


@admin.register(QuizType)
class QuizTypeAdmin(admin.ModelAdmin):
    list_display = ["code", "name_en", "name_ar"]
    search_fields = ["code", "name_en", "name_ar"]
    ordering = ["code"]
    list_per_page = 50

    def has_module_permission(self, request):
        return getattr(getattr(request.user, "role", None), "role", None) == "admin"

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)


@admin.register(PromotionFormula)
class PromotionFormulaAdmin(admin.ModelAdmin):
    list_display = [
        "academic_year_level", "course_offering", "overall_pass_percent",
        "evaluation_starts_on", "evaluation_ends_on", "created_by", "updated_at",
    ]
    list_filter = ["academic_year_level"]
    raw_id_fields = ["created_by", "updated_by"]
    ordering = ["-created_at"]
    list_per_page = 50
    # Nullable displayed relations are not auto-joined by Django; include every
    # displayed relation because an explicit list replaces the automatic join.
    list_select_related = [
        "academic_year_level__academic_year",
        "academic_year_level__level",
        "course_offering__course",
        "course_offering__academic_year_level__academic_year",
        "course_offering__academic_year_level__level",
        "created_by",
    ]

    def has_module_permission(self, request):
        return getattr(getattr(request.user, "role", None), "role", None) == "admin"

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)


@admin.register(PromotionRule)
class PromotionRuleAdmin(admin.ModelAdmin):
    list_display = ["formula", "metric", "quiz_type", "weight_percent", "minimum_percent", "ordering"]
    list_filter = ["metric", "formula"]
    ordering = ["formula", "ordering"]
    list_per_page = 50
    raw_id_fields = ["formula"]
    list_select_related = ["formula", "quiz_type"]

    def has_module_permission(self, request):
        return getattr(getattr(request.user, "role", None), "role", None) == "admin"

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)


@admin.register(EvaluationResult)
class EvaluationResultAdmin(admin.ModelAdmin):
    list_display = ["enrollment", "course_offering", "formula", "computed_score", "computed_status", "final_status", "saved_at"]
    list_filter = ["final_status", "formula"]
    search_fields = ["enrollment__student__username"]
    ordering = ["-saved_at"]
    list_per_page = 50
    raw_id_fields = ["enrollment", "course_offering", "overridden_by"]
    list_select_related = [
        "enrollment__student",
        "enrollment__academic_year_level__academic_year",
        "enrollment__academic_year_level__level",
        "enrollment__course_offering__course",
        "enrollment__course_offering__academic_year_level__academic_year",
        "enrollment__course_offering__academic_year_level__level",
        "course_offering__course",
        "course_offering__academic_year_level__academic_year",
        "course_offering__academic_year_level__level",
        "formula",
    ]
    readonly_fields = [
        "formula", "enrollment", "course_offering", "computed_score", "computed_status",
        "final_status", "metric_snapshot", "override_note", "overridden_by",
        "overridden_at", "calculated_at", "saved_at",
    ]

    def has_module_permission(self, request):
        return getattr(getattr(request.user, "role", None), "role", None) in {"admin", "staff"}

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PromotionHistory)
class PromotionHistoryAdmin(admin.ModelAdmin):
    list_display = [
        "student", "source_year_level", "destination_year_level",
        "outcome", "promotion_method", "score", "final_status", "actor", "reason", "created_at",
    ]
    list_filter = ["outcome", "source_year_level"]
    search_fields = ["student__username"]
    ordering = ["-created_at"]
    list_per_page = 50
    raw_id_fields = ["student", "actor", "override_actor", "source_enrollment", "destination_enrollment"]
    list_select_related = [
        "student",
        "source_year_level__academic_year",
        "source_year_level__level",
        "destination_year_level__academic_year",
        "destination_year_level__level",
        "actor",
    ]
    readonly_fields = [
        "evaluation_result", "source_enrollment", "destination_enrollment",
        "student", "source_year_level", "destination_year_level",
        "outcome", "score", "computed_status", "final_status",
        "override_note", "override_actor", "exceptional_offering_ids",
        "formula_snapshot", "promotion_method", "reason", "actor", "created_at",
    ]

    def has_add_permission(self, request):
        return False

    def has_module_permission(self, request):
        return getattr(getattr(request.user, "role", None), "role", None) in {"admin", "staff"}

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(HistoricalAcademicSummary)
class HistoricalAcademicSummaryAdmin(admin.ModelAdmin):
    list_display = ["student", "academic_year_level", "outcome", "certificate_eligible", "promoted_at", "reviewed_by"]
    list_filter = ["outcome", "certificate_eligible", "academic_year_level"]
    search_fields = ["student__username", "student__first_name", "student__last_name", "source_name"]
    ordering = ["-created_at"]
    list_per_page = 50
    raw_id_fields = ["student", "reviewed_by"]
    list_select_related = [
        "student",
        "academic_year_level__academic_year",
        "academic_year_level__level",
        "reviewed_by",
    ]
    readonly_fields = ["source_key", "created_at", "updated_at", "promoted_at"]

    def has_module_permission(self, request):
        return _is_admin_user(request)

    def has_view_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_change_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MigrationReviewItem)
class MigrationReviewItemAdmin(admin.ModelAdmin):
    list_display = ["item_type", "severity", "object_id", "resolved", "created_at"]
    list_filter = ["severity", "item_type", "resolved"]
    readonly_fields = ["item_type", "severity", "object_id", "message", "resolved", "created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GraduationGalleryItem)
class GraduationGalleryItemAdmin(AcademicContentReadOnlyAdmin):
    """Inspection-only admin; mutations go through the gallery manage page."""

    list_display = ["original_filename", "academic_year_level", "kind", "created_at"]
    list_filter = ["kind", "academic_year_level__academic_year", "academic_year_level__level"]
    search_fields = ["original_filename", "display_key", "original_key"]
    ordering = ["-created_at", "-pk"]
    list_per_page = 50

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "academic_year_level__academic_year", "academic_year_level__level", "uploaded_by"
        )


@admin.register(GraduationGalleryJob)
class GraduationGalleryJobAdmin(AcademicContentReadOnlyAdmin):
    """Inspection-only admin; jobs are created by the gallery manage page."""

    list_display = ["original_filename", "academic_year_level", "status", "processed_files", "failed_files", "created_at"]
    list_filter = ["status"]
    search_fields = ["original_filename", "staging_key", "public_id"]
    ordering = ["-created_at", "-pk"]
    list_per_page = 50

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "academic_year_level__academic_year", "academic_year_level__level", "created_by"
        )


@admin.register(MobileAppRelease)
class MobileAppReleaseAdmin(AcademicContentReadOnlyAdmin):
    """Inspection-only admin; publishing goes through the app-release page."""

    list_display = ["version_name", "version_code", "file_size", "created_at"]
    ordering = ["-version_code", "-pk"]
    list_per_page = 50


@admin.register(MobileDownloadPolicy)
class MobileDownloadPolicyAdmin(AdminOnlyModelAdmin):
    """Editable fallback for the in-app vs on-device download switches."""

    list_display = [
        "singleton",
        "in_app_download_enabled",
        "device_download_enabled",
        "updated_at",
    ]
    readonly_fields = ["updated_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MobilePushSettings)
class MobilePushSettingsAdmin(AdminOnlyModelAdmin):
    """Editable fallback for the Expo mobile push master switch."""

    list_display = [
        "singleton",
        "expo_push_enabled",
        "updated_at",
    ]
    readonly_fields = ["updated_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MobileAppUpdatePolicy)
class MobileAppUpdatePolicyAdmin(AdminOnlyModelAdmin):
    """Editable fallback for the force/optional update policy per platform."""

    list_display = [
        "platform",
        "is_enabled",
        "min_version_code",
        "latest_version_code",
        "update_url",
        "updated_at",
    ]
    list_filter = ["platform", "is_enabled"]
    readonly_fields = ["updated_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StudentBanner)
class StudentBannerAdmin(AcademicContentReadOnlyAdmin):
    """Inspection-only admin; edits go through the banner page."""

    list_display = ["title", "is_active", "created_at"]
    list_filter = ["is_active"]
    search_fields = ["title", "body"]
    ordering = ["-created_at", "-pk"]
    list_per_page = 50


@admin.register(QuizSettings)
class QuizSettingsAdmin(AdminOnlyModelAdmin):
    """Editable fallback for the quiz policy; edits go through Quiz Settings."""

    list_display = [
        "singleton",
        "release_answers_to_unsolved",
        "require_all_answers",
        "exam_reminders_enabled",
        "exam_reminder_offsets",
        "updated_at",
    ]
    readonly_fields = ["updated_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SignupSettings)
class SignupSettingsAdmin(AdminOnlyModelAdmin):
    """Editable fallback for the public signup form controls; edits go through Signup Settings."""

    list_display = ["singleton", "is_open", "intake_scope", "updated_at"]
    readonly_fields = ["updated_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MediaProcessingJob)
class MediaProcessingJobAdmin(admin.ModelAdmin):
    """Inspection-only admin for durable media-processing job state."""

    list_display = [
        "original_filename", "created_by", "source_kind", "status", "phase",
        "progress", "attempt_count", "attachment_status", "created_at", "finished_at",
    ]
    list_filter = ["status", "source_kind", "attachment_status"]
    search_fields = [
        "public_id", "original_filename", "source_key",
        "error_code", "created_by__username",
    ]
    ordering = ["-created_at", "-pk"]
    list_per_page = 50

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "created_by",
            "lesson__course_offering__course",
            "lesson__course_offering__academic_year_level",
        )

    def has_module_permission(self, request):
        return _is_admin_user(request)

    def has_view_permission(self, request, obj=None):
        return _is_admin_user(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
