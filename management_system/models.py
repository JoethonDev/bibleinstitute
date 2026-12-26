from django.db import models, transaction
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.urls import reverse_lazy
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone
from django.utils.timezone import now
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import re
import uuid
from django.utils.translation import gettext_lazy as _
from django.utils import translation
from django.db.models.functions import Lower, Trim
from django.conf import settings
from .utils.timezones import (
    format_application_datetime,
    format_human_date,
    format_human_datetime,
)
from .utils.search import SearchNormalize
from .managers import CanonicalUserManager
from .utils.validators import normalize_username, normalize_phone
from . import content_cache
from .student_experience.cache import invalidate_student_experience_mode_cache

# Constants
MANAGEMENT_ROLES = ["admin", "staff"]

# Helper Function
def assign_academic_date():
    today = timezone.localdate()
    if today.month < 8 :
        today = today.replace(year=today.year-1)
    return today.replace(month=8)


def default_meeting_weekdays():
    return [6, 1]  # Sunday and Tuesday using datetime.date.weekday().


def default_attendance_entrance_deadline():
    return time(18, 30)


def default_attendance_exit_time():
    return time(20, 30)


class PublicationStatus(models.TextChoices):
    DRAFT = "draft", _("Draft")
    PUBLISHED = "published", _("Published")
    ARCHIVED = "archived", _("Archived")


class StudentMode(models.TextChoices):
    LEGACY = "legacy", _("Legacy student view")
    NEW = "new", _("New student view")


class StudentExperienceOverride(models.TextChoices):
    INHERIT = "inherit", _("Use global student view")
    LEGACY = "legacy", _("Legacy student view")
    NEW = "new", _("New student view")


class MediaProcessingStatus(models.TextChoices):
    AWAITING_UPLOAD = "awaiting_upload", _("Awaiting upload")
    QUEUED = "queued", _("Queued")
    PROCESSING = "processing", _("Processing")
    UPLOADING = "uploading", _("Uploading")
    VERIFYING = "verifying", _("Verifying")
    SUCCEEDED = "succeeded", _("Succeeded")
    FAILED = "failed", _("Failed")
    CANCELLED = "cancelled", _("Cancelled")


class MediaProcessingPhase(models.TextChoices):
    UPLOAD = "upload", _("Upload")
    QUEUED = "queued", _("Queued")
    DOWNLOAD = "download", _("Downloading source")
    PROBE = "probe", _("Inspecting source")
    ENCODE = "encode", _("Processing media")
    UPLOAD_OUTPUT = "upload_output", _("Uploading output")
    VERIFY = "verify", _("Verifying output")
    ATTACH = "attach", _("Attaching to lesson")
    COMPLETE = "complete", _("Complete")
    FAILED = "failed", _("Failed")
    CANCELLED = "cancelled", _("Cancelled")


class MediaCleanupStatus(models.TextChoices):
    NOT_REQUESTED = "not_requested", _("Not requested")
    QUEUED = "queued", _("Cleanup queued")
    RUNNING = "running", _("Cleaning up")
    FAILED = "failed", _("Cleanup failed")
    COMPLETE = "complete", _("Cleanup complete")


class MediaAttachmentStatus(models.TextChoices):
    NOT_REQUESTED = "not_requested", _("Not requested")
    PENDING = "pending", _("Pending")
    ATTACHED = "attached", _("Attached")
    FAILED = "failed", _("Failed")


# Create your models here.
class Role(models.Model):
    ROLES = [
        ("admin", _("Admin")),
        ("staff", _("Staff")),
        ("moderator", _("Moderator")),
        ("student", _("Student")),
    ]
    # Fields
    role = models.CharField(
        max_length=20,
        choices=ROLES, 
        unique=True
    )

    def __str__(self):
        return self.get_role_display()
    

class User(AbstractUser):
    objects = CanonicalUserManager()

    class Meta:
        indexes = [
            models.Index(
                fields=["last_name", "first_name", "username"],
                name="user_name_order_idx",
            ),
            models.Index(
                fields=["application_status", "-date_joined", "-id"],
                name="user_app_status_date_idx",
            ),
            models.Index(
                Case(
                    When(application_status="pending", then=Value(0)),
                    default=Value(1),
                    output_field=models.IntegerField(),
                ),
                F("date_joined").desc(),
                F("id").desc(),
                name="user_app_order_idx",
            ),
            GinIndex(OpClass(SearchNormalize("username"), name="gin_trgm_ops"), name="user_username_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("email"), name="gin_trgm_ops"), name="user_email_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("first_name"), name="gin_trgm_ops"), name="user_first_name_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("last_name"), name="gin_trgm_ops"), name="user_last_name_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("priest_name"), name="gin_trgm_ops"), name="user_priest_name_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("phone"), name="gin_trgm_ops"), name="user_phone_trgm_idx"),
            models.Index(fields=["phone_normalized"], name="user_phone_normalized_idx"),
            GinIndex(OpClass(SearchNormalize("identity_number"), name="gin_trgm_ops"), name="user_identity_trgm_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(username=Lower(Trim("username"))),
                name="user_username_canonical",
            ),
        ]

    role = models.ForeignKey(Role, on_delete=models.DO_NOTHING, null=True, blank=True)
    joined_date = models.DateField(null=False, default=assign_academic_date)
    time_zone = models.CharField(max_length=64, default=settings.TIME_ZONE)

    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    # Derived by User.save() only; a bulk_create/update(phone=...) must set it
    # explicitly or Telegram phone linking will not find the account.
    phone_normalized = models.CharField(max_length=32, blank=True, default="", editable=False)
    priest_name = models.CharField(max_length=255, null=True, blank=True)
    priest_phone = models.CharField(max_length=20, null=True, blank=True)
    church = models.CharField(max_length=255, null=True, blank=True)
    city = models.CharField(max_length=255, null=True, blank=True)
    country = models.CharField(max_length=100, null=True, blank=True)
    education_or_job = models.CharField(max_length=255, null=True, blank=True)
    service = models.CharField(max_length=255, null=True, blank=True)

    STUDY_MODES = [("online", _("Online")), ("offline", _("Offline"))]
    study_mode = models.CharField(max_length=10, choices=STUDY_MODES, null=True, blank=True)
    study_mode_override = models.BooleanField(default=False)
    student_experience_override = models.CharField(
        max_length=10,
        choices=StudentExperienceOverride.choices,
        default=StudentExperienceOverride.INHERIT,
        editable=False,
    )
    quiz_reminders_enabled = models.BooleanField(
        default=True,
        help_text=_("Send exam reminders for quizzes this student has not taken."),
    )
    # Per-account login lockout. Failures are counted in the login view; a
    # locked account is refused before the password is checked. A successful
    # login or an admin unlock clears both fields.
    failed_login_count = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    IDENTITY_TYPES = [("national_id", _("National ID")), ("passport", _("Passport"))]
    identity_type = models.CharField(max_length=20, choices=IDENTITY_TYPES, null=True, blank=True)
    identity_number = models.CharField(max_length=50, null=True, blank=True, unique=True)

    identity_front_key = models.CharField(max_length=500, null=True, blank=True)
    identity_back_key = models.CharField(max_length=500, null=True, blank=True)
    payment_key = models.CharField(max_length=500, null=True, blank=True)
    profile_image_key = models.CharField(max_length=500, null=True, blank=True)
    identity_front_preview_key = models.CharField(max_length=500, null=True, blank=True)
    identity_back_preview_key = models.CharField(max_length=500, null=True, blank=True)
    payment_preview_key = models.CharField(max_length=500, null=True, blank=True)
    profile_image_preview_key = models.CharField(max_length=500, null=True, blank=True)

    APPLICATION_STATUSES = [("pending", _("Pending")), ("active", _("Active")), ("declined", _("Declined"))]
    application_status = models.CharField(max_length=10, choices=APPLICATION_STATUSES, default="active")

    decided_by = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_notes = models.TextField(null=True, blank=True)

    qr_token = models.CharField(max_length=64, unique=True, null=True, blank=True)

    def save(self, *args, **kwargs):
        self.username = normalize_username(self.username)
        normalized_phone = normalize_phone(self.phone) or ""
        if self.phone_normalized != normalized_phone:
            self.phone_normalized = normalized_phone
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"phone_normalized"}
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"username"}
        if not self.role_id:
            try:
                default_role = Role.objects.get(role='student')
                self.role = default_role
            except Role.DoesNotExist:
                pass
        super().save(*args, **kwargs)

    @property
    def telegram_display_identity(self) -> str:
        """Canonical "Full Name (@username)" identity label for Telegram support."""
        name = self.get_full_name().strip() or self.username
        if self.username and self.username != name:
            return f"{name} (@{self.username})"
        return name

    def serialize_pagination(self):
        """Students table row projection.

        The Students table renders its own row template, so the projection
        carries the identity, decision, mode and timestamps that template
        consumes instead of a positional cell list.
        """
        return {
            "id": self.pk,
            "username": self.username,
            "display_name": self.get_full_name() or self.username,
            "application_status": self.application_status,
            "application_status_label": self.get_application_status_display(),
            "study_mode": self.study_mode or "",
            "study_mode_label": self.get_study_mode_display() if self.study_mode else "",
            "role_code": self.role.role if self.role else "",
            "role_label": self.role.get_role_display() if self.role else "",
            "is_active": self.is_active,
            "joined_date": self.joined_date.strftime("%d/%m/%Y") if self.joined_date else "",
            "last_login": self.last_login,
            "url": reverse_lazy("user-profile", args=[self.pk]),
        }


class TelegramBotConfig(models.Model):
    """The single encrypted Telegram bot configuration for this deployment."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    token_ciphertext = models.TextField(blank=True, default="")
    webhook_secret_ciphertext = models.TextField(blank=True, default="")
    bot_id = models.BigIntegerField(null=True, blank=True)
    bot_username = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=False)
    webhook_url = models.URLField(blank=True, default="")
    activated_at = models.DateTimeField(null=True, blank=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    activated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_activated_configs",
    )
    deactivated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_deactivated_configs",
    )
    last_validated_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=Q(is_active=True),
                name="telegram_one_active_config",
            ),
        ]
        verbose_name = _("Telegram Bot Configuration")
        verbose_name_plural = _("Telegram Bot Configurations")

    def __str__(self):
        return self.bot_username or str(_("Telegram Bot Configuration"))


class TelegramAccount(models.Model):
    """A single private Telegram identity linked to one eligible LMS user."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="telegram_account",
    )
    telegram_user_id = models.BigIntegerField(unique=True)
    telegram_chat_id = models.BigIntegerField(unique=True)
    # Normalized phone from the Telegram contact a student shared when linking.
    # Token-based links do not share a phone, so this stays NULL for them.
    phone = models.CharField(max_length=32, null=True, blank=True)
    linked_at = models.DateTimeField(auto_now_add=True)
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    last_outbound_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        indexes = [
            models.Index(fields=["is_active", "user"], name="telegram_account_active_idx"),
        ]

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class TelegramLinkToken(models.Model):
    """A short-lived (15 min) one-time LMS-to-Telegram linking token."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="telegram_link_tokens")
    token_digest = models.CharField(max_length=64, unique=True)
    token_ciphertext = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    linked_account = models.ForeignKey(
        TelegramAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="link_tokens",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(used_at__isnull=True, revoked_at__isnull=True),
                name="telegram_one_current_link_token",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "created_at"], name="telegram_link_user_created_idx"),
        ]

    def __str__(self):
        return f"Telegram link token for {self.user.username}"


class TelegramWebhookUpdate(models.Model):
    """Durable deduplication record for accepted private-chat webhook updates."""

    bot_id = models.BigIntegerField()
    update_id = models.BigIntegerField()
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    processing_error = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot_id", "update_id"],
                name="telegram_webhook_bot_update_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["bot_id", "processed_at"], name="telegram_webhook_pending_idx"),
        ]

    def __str__(self):
        return f"Telegram update {self.update_id}"


class TelegramNotificationDelivery(models.Model):
    """Durable, idempotent academic and announcement delivery state."""

    class NotificationType(models.TextChoices):
        LESSON_PUBLISHED = "lesson_published", _("Lesson published")
        QUIZ_OPENING = "quiz_opening", _("Exam opening")
        QUIZ_REMINDER = "quiz_reminder", _("Exam reminder")
        ANNOUNCEMENT = "announcement", _("Announcement")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    class DeletionStatus(models.TextChoices):
        DELETED = "deleted", _("Deleted")
        EXPIRED = "expired", _("Expired")
        FAILED = "failed", _("Failed")

    idempotency_key = models.CharField(max_length=255, unique=True)
    notification_type = models.CharField(max_length=32, choices=NotificationType.choices)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="telegram_notification_deliveries")
    telegram_account = models.ForeignKey(
        TelegramAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notification_deliveries",
    )
    telegram_chat_id = models.BigIntegerField(null=True, blank=True)
    bot_config = models.ForeignKey(
        "TelegramBotConfig",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="notification_deliveries",
        help_text="Bot that sent this message; deletion must use the same bot.",
    )
    student_notification = models.ForeignKey(
        "StudentNotification",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_deliveries",
    )
    lesson = models.ForeignKey(
        "Lesson",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_notification_deliveries",
    )
    quiz = models.ForeignKey(
        "Quiz",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_notification_deliveries",
    )
    announcement = models.ForeignKey(
        "Announcement",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_deliveries",
    )
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    telegram_message_id = models.BigIntegerField(null=True, blank=True)
    telegram_deletion_status = models.CharField(
        max_length=16,
        choices=DeletionStatus.choices,
        blank=True,
        default="",
    )
    telegram_deleted_at = models.DateTimeField(null=True, blank=True)
    telegram_deleted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="deleted_telegram_notification_messages",
    )
    telegram_deletion_error = models.CharField(max_length=500, blank=True, default="")
    last_error = models.CharField(max_length=500, blank=True, default="")
    content_snapshot = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        notification_type="lesson_published",
                        quiz__isnull=True,
                        announcement__isnull=True,
                    )
                    | models.Q(
                        notification_type="quiz_opening",
                        lesson__isnull=True,
                        announcement__isnull=True,
                    )
                    | models.Q(
                        notification_type="quiz_reminder",
                        lesson__isnull=True,
                        announcement__isnull=True,
                    )
                    | models.Q(
                        notification_type="announcement",
                        lesson__isnull=True,
                        quiz__isnull=True,
                    )
                ),
                name="telegram_delivery_source_matches_type",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "scheduled_for"], name="tg_delivery_due_idx"),
            models.Index(fields=["user", "status"], name="tg_delivery_user_status_idx"),
            models.Index(fields=["notification_type", "lesson"], name="tg_delivery_lesson_idx"),
            models.Index(fields=["notification_type", "quiz"], name="tg_delivery_quiz_idx"),
            models.Index(
                fields=["notification_type", "announcement"],
                name="tg_delivery_announcement_idx",
            ),
        ]

    def __str__(self):
        return self.idempotency_key


class StudentMobileSession(models.Model):
    """Revocable mobile bearer-session state with digest-only token storage."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="mobile_sessions",
    )
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["user", "revoked_at", "expires_at"],
                name="mobile_session_user_idx",
            ),
        ]

    def __str__(self):
        return f"Mobile session for {self.user.username}"


class MobileBiometricCredential(models.Model):
    """Digest-only device credential used to issue a fresh mobile session."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="mobile_biometric_credentials",
    )
    installation_id = models.CharField(max_length=128, unique=True)
    credential_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["user", "revoked_at"],
                name="mobile_bio_user_idx",
            ),
        ]

    def __str__(self):
        return f"Mobile biometric credential for {self.user.username}"


class MobileOtpChallenge(models.Model):
    """Digest-only, one-use Telegram OTP challenge for mobile login."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        CONSUMED = "consumed", _("Consumed")
        EXPIRED = "expired", _("Expired")
        LOCKED = "locked", _("Locked")
        FAILED = "failed", _("Failed")

    challenge_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="mobile_otp_challenges",
    )
    installation_id = models.CharField(max_length=128, blank=True, default="")
    otp_digest = models.CharField(max_length=64, editable=False)
    purpose = models.CharField(max_length=16, default="login")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    telegram_message_id = models.BigIntegerField(null=True, blank=True)
    delivery_error = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["student", "purpose", "installation_id"],
                condition=models.Q(status__in=["queued", "sending", "sent"]),
                name="mobile_otp_one_active_challenge",
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_count__gte=0) & models.Q(attempt_count__lte=5),
                name="mobile_otp_attempts_bounded",
            ),
        ]
        indexes = [
            models.Index(
                fields=["student", "purpose", "status", "expires_at"],
                name="mobile_otp_student_status_idx",
            ),
            models.Index(
                fields=["status", "expires_at"],
                name="mobile_otp_due_idx",
            ),
        ]

    def __str__(self):
        return str(self.challenge_id)


class MobilePushDevice(models.Model):
    """One Expo push subscription belonging to one mobile installation.

    An install that declined notification permission is recorded without a
    push token (`expo_push_token` NULL) and stays inactive, so opted-out
    installs are visible without ever being push targets.
    """

    class Platform(models.TextChoices):
        ANDROID = "android", _("Android")
        IOS = "ios", _("iOS")

    class Language(models.TextChoices):
        ARABIC = "ar", _("Arabic")
        ENGLISH = "en", _("English")

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="mobile_push_devices",
    )
    expo_push_token = models.CharField(max_length=255, unique=True, null=True, blank=True)
    installation_id = models.CharField(max_length=128)
    platform = models.CharField(max_length=16, choices=Platform.choices)
    language = models.CharField(
        max_length=2,
        choices=Language.choices,
        default=Language.ARABIC,
    )
    is_active = models.BooleanField(default=True)
    disabled_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["installation_id"],
                name="mobile_device_install_unique",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_active=True, disabled_at__isnull=True)
                    | models.Q(is_active=False, disabled_at__isnull=False)
                ),
                name="mobile_device_active_state_consistent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "is_active"],
                name="mobile_device_user_active_idx",
            ),
        ]

    def __str__(self):
        return f"{self.user.username} mobile device ({self.platform})"


class Announcement(models.Model):
    """One admin-authored notification fanned out to the student inbox."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")
        CANCELLED = "cancelled", _("Cancelled")

    academic_year = models.ForeignKey(
        "AcademicYear",
        on_delete=models.PROTECT,
        related_name="announcements",
    )
    levels = models.ManyToManyField(
        "Level",
        blank=True,
        related_name="announcements",
        help_text=_("With no level selected the announcement targets every active student."),
    )
    title = models.CharField(max_length=255)
    body = models.TextField()
    action_label = models.CharField(max_length=80, blank=True, default="")
    action_url = models.CharField(max_length=2048, blank=True, default="")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_announcements",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    scheduled_for = models.DateTimeField(null=True, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    ~models.Q(title="")
                    & ~models.Q(body="")
                ),
                name="announcement_content_not_empty",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(action_label="", action_url="")
                    | (models.Q(action_label__gt="") & models.Q(action_url__gt=""))
                ),
                name="announcement_action_pair",
            ),
        ]
        indexes = [
            models.Index(fields=["-created_at", "-id"], name="announcement_recent_idx"),
            models.Index(fields=["status", "updated_at"], name="announcement_status_idx"),
            models.Index(fields=["status", "scheduled_for"], name="announcement_sched_idx"),
        ]

    def __str__(self):
        return self.title


NOTIFICATION_GROUP_FIELDS = (
    "notification_type",
    "entity_id",
    "offering_id",
    "announcement_id",
)
SUPPORT_GROUP_FIELDS = ("body_ar", "body_en", "idempotency_key")
NOTIFICATION_IDENTITY_FIELDS = NOTIFICATION_GROUP_FIELDS + SUPPORT_GROUP_FIELDS


def notification_message_identity(notification) -> dict[str, object]:
    """Return the filter that selects every recipient of the same message.

    The title is not part of the identity: editing a message's title must not
    split one event into two history rows. A private support message is the
    exception - its body is the message, and its idempotency key (one outbound
    reply) keeps two generic-bodied replies in separate groups.
    """

    identity = {field: getattr(notification, field) for field in NOTIFICATION_GROUP_FIELDS}
    if notification.notification_type == "support_message":
        identity.update(
            {field: getattr(notification, field) for field in SUPPORT_GROUP_FIELDS}
        )
    return identity


def student_notification_group_key(notification) -> str:
    """Stable hash of the message identity shared by every recipient row.

    The history page groups by this one indexed column instead of grouping the
    whole table on text columns. This is the only definition of the identity;
    the recipient fallback and the history grouping both use it.
    """

    identity = notification_message_identity(notification)
    payload = [
        identity[field] if identity[field] is not None else 0
        for field in identity
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


class StudentNotification(models.Model):
    """One durable, student-visible academic notification event."""
    class NotificationType(models.TextChoices):
        LESSON_PUBLISHED = "lesson_published", _("Lesson published")
        QUIZ_OPENING = "quiz_opening", _("Exam opening")
        QUIZ_REMINDER = "quiz_reminder", _("Exam reminder")
        ANNOUNCEMENT = "announcement", _("Announcement")
        SUPPORT_MESSAGE = "support_message", _("Support message")

    class NavigationType(models.TextChoices):
        LESSON = "lesson", _("Lesson")
        QUIZ = "quiz", _("Exam")
        SUPPORT = "support", _("Support chat")
        NONE = "none", _("None")

    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="student_notifications",
    )
    notification_type = models.CharField(
        max_length=32,
        choices=NotificationType.choices,
    )
    lesson = models.ForeignKey(
        "Lesson",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_notifications",
    )
    quiz = models.ForeignKey(
        "Quiz",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_notifications",
    )
    announcement = models.ForeignKey(
        "Announcement",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notifications",
    )
    effective_opening_at = models.DateTimeField(null=True, blank=True)
    effective_closing_at = models.DateTimeField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    group_key = models.CharField(max_length=64, blank=True, default="", editable=False)
    redelivery_job = models.ForeignKey(
        "AdminOperationJob", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="notification_copies",
    )
    redelivery_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="redeliveries",
    )
    inbox_visible = models.BooleanField(default=True)
    is_manual_redelivery = models.BooleanField(default=False)
    title_ar = models.CharField(max_length=255)
    body_ar = models.TextField()
    title_en = models.CharField(max_length=255)
    body_en = models.TextField()
    action_label = models.CharField(max_length=80, blank=True, default="")
    action_url = models.CharField(max_length=2048, blank=True, default="")
    navigation_type = models.CharField(
        max_length=16,
        choices=NavigationType.choices,
    )
    offering_id = models.PositiveBigIntegerField()
    entity_id = models.PositiveBigIntegerField()
    scheduled_for = models.DateTimeField()
    push_expires_at = models.DateTimeField()
    cancelled_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawn_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="withdrawn_student_notifications",
    )
    inbox_withdrawn_at = models.DateTimeField(null=True, blank=True)
    web_push_withdrawn_at = models.DateTimeField(null=True, blank=True)
    mobile_push_withdrawn_at = models.DateTimeField(null=True, blank=True)
    telegram_withdrawn_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        notification_type="lesson_published",
                        quiz__isnull=True,
                        navigation_type="lesson",
                        effective_opening_at__isnull=True,
                        effective_closing_at__isnull=True,
                    )
                    | models.Q(
                        notification_type="quiz_opening",
                        lesson__isnull=True,
                        navigation_type="quiz",
                        effective_opening_at__isnull=False,
                        effective_closing_at__isnull=False,
                    )
                    | models.Q(
                        notification_type="quiz_reminder",
                        lesson__isnull=True,
                        navigation_type="quiz",
                        effective_opening_at__isnull=False,
                        effective_closing_at__isnull=False,
                    )
                    | models.Q(
                        notification_type="announcement",
                        lesson__isnull=True,
                        quiz__isnull=True,
                        navigation_type="none",
                        effective_opening_at__isnull=True,
                        effective_closing_at__isnull=True,
                    )
                    | models.Q(
                        notification_type="support_message",
                        lesson__isnull=True,
                        quiz__isnull=True,
                        announcement__isnull=True,
                        navigation_type="support",
                        effective_opening_at__isnull=True,
                        effective_closing_at__isnull=True,
                    )
                ),
                name="student_notification_source_type_match",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(offering_id__gt=0, entity_id__gt=0)
                    | models.Q(
                        notification_type__in=("announcement", "support_message"),
                        offering_id=0,
                        entity_id=0,
                    )
                ),
                name="student_notification_route_ids_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(push_expires_at__gt=models.F("scheduled_for")),
                name="student_notification_push_expiry_after_schedule",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(action_label="", action_url="")
                    | (models.Q(action_label__gt="") & models.Q(action_url__gt=""))
                ),
                name="student_notification_action_pair",
            ),
        ]
        indexes = [
            models.Index(
                fields=["student", "read_at", "created_at"],
                name="student_notification_inbox_idx",
            ),
            models.Index(
                fields=["scheduled_for", "notification_type"],
                name="student_notification_due_idx",
            ),
            models.Index(
                fields=["cancelled_at", "scheduled_for"],
                name="student_notif_cancel_idx",
            ),
            models.Index(
                fields=["scheduled_for", "push_expires_at", "cancelled_at"],
                name="student_notif_push_due_idx",
            ),
            models.Index(fields=["-created_at", "-id"], name="notif_history_recent_idx"),
            models.Index(
                fields=["student", "-created_at", "-id"],
                name="notif_history_student_idx",
            ),
            models.Index(
                fields=["student", "notification_type", "-created_at"],
                name="notif_history_student_type_idx",
            ),
            models.Index(fields=["notification_type", "entity_id", "offering_id"], name="notif_history_event_idx"),
            models.Index(fields=["group_key"], name="notif_history_group_idx"),
            GinIndex(OpClass(SearchNormalize("title_ar"), name="gin_trgm_ops"), name="notif_history_title_ar_idx"),
            GinIndex(OpClass(SearchNormalize("title_en"), name="gin_trgm_ops"), name="notif_history_title_en_idx"),
        ]

    def __str__(self):
        return self.idempotency_key

    def save(self, *args, **kwargs):
        self.group_key = student_notification_group_key(self)
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"group_key"}
        super().save(*args, **kwargs)


class PushDelivery(models.Model):
    """Per-device Expo delivery state for one logical notification."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        TICKETED = "ticketed", _("Ticketed")
        DELIVERED = "delivered", _("Delivered")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    notification = models.ForeignKey(
        StudentNotification,
        on_delete=models.CASCADE,
        related_name="push_deliveries",
    )
    device = models.ForeignKey(
        MobilePushDevice,
        on_delete=models.CASCADE,
        related_name="push_deliveries",
    )
    expo_ticket_id = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    error_code = models.CharField(max_length=80, blank=True, default="")
    error_message = models.CharField(max_length=500, blank=True, default="")
    attempt_count = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    ticketed_at = models.DateTimeField(null=True, blank=True)
    receipt_checked_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["notification", "device"],
                name="push_delivery_notification_device_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_count__gte=0) & models.Q(attempt_count__lte=3),
                name="push_delivery_attempts_bounded",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "next_attempt_at"],
                name="push_delivery_due_idx",
            ),
            models.Index(
                fields=["notification", "status"],
                name="push_delivery_notification_idx",
            ),
        ]

    def __str__(self):
        return f"Push delivery {self.notification_id}/{self.device_id}"


class WebPushSubscription(models.Model):
    """One browser PushSubscription for a signed-in account and language."""

    class Language(models.TextChoices):
        ARABIC = "ar", _("Arabic")
        ENGLISH = "en", _("English")

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="web_push_subscriptions",
    )
    endpoint = models.TextField()
    endpoint_hash = models.CharField(max_length=64)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    language = models.CharField(
        max_length=2,
        choices=Language.choices,
        default=Language.ARABIC,
    )
    user_agent = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)
    disabled_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    enabled_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "endpoint_hash"],
                name="web_push_subscription_user_endpoint_unique",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_active=True, disabled_at__isnull=True)
                    | models.Q(is_active=False, disabled_at__isnull=False)
                ),
                name="web_push_subscription_active_state_consistent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "is_active"],
                name="web_push_user_active_idx",
            ),
            models.Index(
                fields=["is_active", "language"],
                name="web_push_active_language_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        self.endpoint_hash = hashlib.sha256(
            (self.endpoint or "").encode("utf-8")
        ).hexdigest()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} web push ({self.language})"


class WebPushDelivery(models.Model):
    """Per-subscription Web Push state for one durable notification."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        DELIVERED = "delivered", _("Delivered")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    notification = models.ForeignKey(
        StudentNotification,
        on_delete=models.CASCADE,
        related_name="web_push_deliveries",
    )
    subscription = models.ForeignKey(
        WebPushSubscription,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    error_code = models.CharField(max_length=80, blank=True, default="")
    error_message = models.CharField(max_length=500, blank=True, default="")
    attempt_count = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["notification", "subscription"],
                name="web_push_delivery_notification_subscription_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_count__gte=0) & models.Q(attempt_count__lte=3),
                name="web_push_delivery_attempts_bounded",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "next_attempt_at"],
                name="web_push_delivery_due_idx",
            ),
            models.Index(
                fields=["notification", "status"],
                name="web_push_delivery_notif_idx",
            ),
        ]

    def __str__(self):
        return f"Web push delivery {self.notification_id}/{self.subscription_id}"


class WebAuthnCredential(models.Model):
    """A browser WebAuthn public-key credential bound to one account."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="webauthn_credentials",
    )
    credential_id = models.CharField(max_length=1024, unique=True)
    public_key = models.TextField()
    sign_count = models.PositiveBigIntegerField(default=0)
    transports = models.JSONField(default=list, blank=True)
    label = models.CharField(max_length=80)
    aaguid = models.CharField(max_length=36, blank=True, default="")
    backup_eligible = models.BooleanField(default=False)
    backup_state = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(label=""),
                name="webauthn_credential_label_not_empty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "is_active"],
                name="webauthn_user_active_idx",
            ),
        ]

    def __str__(self):
        return f"{self.user.username} passkey {self.label}"


class TelegramConversation(models.Model):
    """One durable support conversation per student at a time."""

    class Status(models.TextChoices):
        OPEN = "open", _("Open")
        CLAIMED = "claimed", _("Claimed")
        HANDLED = "handled", _("Resolved")
        BLOCKED = "blocked", _("Blocked")

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="telegram_conversations")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    claimed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_telegram_conversations",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="resolved_telegram_conversations",
    )
    last_message_at = models.DateTimeField(null=True, blank=True)
    admin_read_at = models.DateTimeField(null=True, blank=True)
    admin_read_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="read_telegram_conversations",
    )
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(status__in=["open", "claimed"]),
                name="telegram_one_active_conversation",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "last_message_at"], name="tg_conversation_status_idx"),
            models.Index(fields=["last_message_at"], name="tg_conversation_last_msg_idx"),
            models.Index(fields=["user", "status"], name="tg_conversation_user_idx"),
        ]

    def __str__(self):
        return f"Telegram conversation {self.pk}"


class TelegramMessage(models.Model):
    """Inbound/outbound support history without exposing Telegram identities."""

    class Direction(models.TextChoices):
        INBOUND = "inbound", _("Inbound")
        OUTBOUND = "outbound", _("Outbound")

    class ContentType(models.TextChoices):
        TEXT = "text", _("Text")
        PHOTO = "photo", _("Photo")
        DOCUMENT = "document", _("Document")
        VIDEO = "video", _("Video")
        VOICE = "voice", _("Voice")
        AUDIO = "audio", _("Audio")
        DIGEST = "digest", _("Digest")
        UNSUPPORTED = "unsupported", _("Unsupported")

    class DeliveryStatus(models.TextChoices):
        RECEIVED = "received", _("Received")
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        UNKNOWN = "unknown", _("Delivery outcome unknown")

    class Origin(models.TextChoices):
        TELEGRAM = "telegram", _("Via Telegram")
        WEB = "web", _("Via Web")

    class Resolution(models.TextChoices):
        DELETED = "deleted", _("Deleted")
        EDITED = "edited", _("Edited")
        EXPIRED = "expired", _("Expired")
        FAILED = "failed", _("Failed")
        UNAVAILABLE = "unavailable", _("Bot unavailable")

    class DeletionStatus(models.TextChoices):
        DELETED = "deleted", _("Deleted")
        EXPIRED = "expired", _("Expired")
        FAILED = "failed", _("Failed")

    conversation = models.ForeignKey(TelegramConversation, on_delete=models.CASCADE, related_name="messages")
    direction = models.CharField(max_length=16, choices=Direction.choices)
    sender_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_messages",
    )
    telegram_chat_id = models.BigIntegerField(null=True, blank=True)
    telegram_message_id = models.BigIntegerField(null=True, blank=True)
    telegram_update_id = models.BigIntegerField(null=True, blank=True)
    reply_to_telegram_message_id = models.BigIntegerField(null=True, blank=True)
    source_message = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="linked_messages",
        help_text="For digest rows: the student message announced. For replies: the student message answered.",
    )
    resolved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="resolved_telegram_digests",
    )
    resolution_reply = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="resolved_digests",
    )
    content_type = models.CharField(max_length=16, choices=ContentType.choices)
    origin = models.CharField(max_length=16, choices=Origin.choices, blank=True, default="")
    text = models.TextField(blank=True, default="")
    delivery_status = models.CharField(max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.RECEIVED)
    delivery_error = models.CharField(max_length=500, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution = models.CharField(max_length=16, choices=Resolution.choices, blank=True, default="")
    answered_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="answered_telegram_messages",
        help_text="Admin whose confirmed reply answered this inbound student message.",
    )
    answered_at = models.DateTimeField(null=True, blank=True)
    answer_reply = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="answered_messages",
        help_text="The confirmed outbound reply that covered this inbound message.",
    )
    covered_message_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Inbound message IDs frozen into a queued reply's answer prefix.",
    )
    bot_config = models.ForeignKey(
        TelegramBotConfig,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="support_messages",
        help_text="Bot configuration used to send this message, when known.",
    )
    telegram_deletion_status = models.CharField(
        max_length=16,
        choices=DeletionStatus.choices,
        blank=True,
        default="",
    )
    telegram_deleted_at = models.DateTimeField(null=True, blank=True)
    telegram_deleted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="deleted_telegram_support_messages",
    )
    telegram_deletion_error = models.CharField(max_length=500, blank=True, default="")
    student_deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the student removed this message from the in-app chat.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["telegram_update_id"],
                condition=models.Q(telegram_update_id__isnull=False),
                name="telegram_message_update_unique",
            ),
            models.UniqueConstraint(
                fields=["telegram_chat_id", "telegram_message_id"],
                condition=models.Q(telegram_chat_id__isnull=False, telegram_message_id__isnull=False),
                name="telegram_message_chat_id_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "created_at"], name="tg_message_conversation_idx"),
            models.Index(fields=["delivery_status", "created_at"], name="tg_message_delivery_idx"),
            models.Index(fields=["conversation", "answered_at"], name="tg_message_answered_idx"),
            GinIndex(
                OpClass(SearchNormalize("text"), name="gin_trgm_ops"),
                name="tg_message_text_trgm_idx",
            ),
        ]

    def __str__(self):
        return f"Telegram message {self.pk}"


class TelegramAttachment(models.Model):
    """Controlled R2 metadata for a supported Telegram attachment."""

    message = models.ForeignKey(TelegramMessage, on_delete=models.CASCADE, related_name="attachments")
    # Empty for files uploaded from the admin dashboard: those are stored in R2
    # first and Telegram never returns a reusable file_id for them.
    telegram_file_id = models.CharField(max_length=255, blank=True, default="")
    media_type = models.CharField(max_length=16)
    r2_key = models.CharField(max_length=1024, blank=True, default="")
    original_name = models.CharField(max_length=255, blank=True, default="")
    mime_type = models.CharField(max_length=255, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    is_available = models.BooleanField(default=False)
    error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["message", "telegram_file_id"],
                condition=~models.Q(telegram_file_id=""),
                name="telegram_attachment_file_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["media_type", "is_available"], name="tg_attachment_media_idx"),
        ]

    def __str__(self):
        return self.original_name or self.telegram_file_id


class TelegramBroadcast(models.Model):
    """An admin-confirmed active-year message sent outside support history."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")

    academic_year = models.ForeignKey(
        "AcademicYear",
        on_delete=models.PROTECT,
        related_name="telegram_broadcasts",
    )
    redelivery_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="redeliveries",
    )
    level = models.ForeignKey(
        "Level",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="telegram_broadcasts",
    )
    message = models.TextField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="created_telegram_broadcasts",
    )
    confirmed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="confirmed_telegram_broadcasts",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="tg_broadcast_status_idx"),
            models.Index(fields=["academic_year", "level"], name="tg_broadcast_target_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(message=""),
                name="tg_broadcast_message_not_empty",
            ),
        ]

    def __str__(self):
        return f"Telegram broadcast {self.pk}"


class TelegramBroadcastAttachment(models.Model):
    """Private R2 metadata for one broadcast attachment."""

    broadcast = models.ForeignKey(
        TelegramBroadcast,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    r2_key = models.CharField(max_length=1024)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=255, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    is_available = models.BooleanField(default=False)
    error = models.CharField(max_length=500, blank=True, default="")
    ordering = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ordering", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["broadcast", "r2_key"],
                name="tg_broadcast_attachment_key_unique",
            ),
        ]

    def __str__(self):
        return self.original_name


class TelegramBroadcastRecipient(models.Model):
    """Immutable-at-queue-time recipient snapshot and delivery state."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")
        UNKNOWN = "unknown", _("Delivery outcome unknown")

    broadcast = models.ForeignKey(
        TelegramBroadcast,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="telegram_broadcast_recipients",
    )
    telegram_account = models.ForeignKey(
        TelegramAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="broadcast_recipients",
    )
    telegram_chat_id = models.BigIntegerField()
    user_username = models.CharField(max_length=150, blank=True, default="")
    user_display_name = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    scheduled_for = models.DateTimeField()
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["broadcast", "user"],
                name="tg_broadcast_recipient_user_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["broadcast", "status", "scheduled_for"], name="tg_broadcast_due_idx"),
            models.Index(fields=["broadcast", "status"], name="tg_bcast_recipient_status_idx"),
            GinIndex(OpClass(SearchNormalize("user_display_name"), name="gin_trgm_ops"), name="tg_recipient_name_trgm_idx"),
        ]

    def __str__(self):
        return f"Broadcast {self.broadcast_id} -> {self.telegram_chat_id}"


class TelegramBroadcastDeliveryMessage(models.Model):
    """Provider message IDs sent to one broadcast recipient, including files."""

    class DeletionStatus(models.TextChoices):
        DELETED = "deleted", _("Deleted")
        EXPIRED = "expired", _("Expired")
        FAILED = "failed", _("Failed")

    recipient = models.ForeignKey(
        TelegramBroadcastRecipient,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="messages",
    )
    telegram_message_id = models.BigIntegerField()
    bot_config = models.ForeignKey(
        TelegramBotConfig,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="broadcast_delivery_messages",
        help_text="Bot that sent this message; deletion must use the same bot.",
    )
    sent_at = models.DateTimeField(default=timezone.now)
    deletion_status = models.CharField(
        max_length=16,
        choices=DeletionStatus.choices,
        blank=True,
        default="",
    )
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="deleted_telegram_broadcast_messages",
    )
    deletion_error = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["recipient", "telegram_message_id"],
                name="tg_broadcast_message_id_unique",
            ),
        ]


class OfflineCity(models.Model):
    name = models.CharField(max_length=255, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="offline_city_name_trgm_idx"),
        ]

    def __str__(self):
        return self.name

class Level(models.Model):
    ordering = models.PositiveIntegerField(unique=True)
    name_en = models.CharField(max_length=255, blank=True, default="")
    name_ar = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ordering"]
        verbose_name = _("Level")
        verbose_name_plural = _("Levels")
        indexes = [
            GinIndex(OpClass(SearchNormalize("name_en"), name="gin_trgm_ops"), name="level_name_en_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("name_ar"), name="gin_trgm_ops"), name="level_name_ar_trgm_idx"),
        ]

    def __str__(self):
        lang = translation.get_language()
        name = self.name_ar if lang == "ar" else self.name_en
        if name:
            return name
        return _("Level %(ordering)d") % {"ordering": self.ordering}

    def clean(self):
        super().clean()
        if self.ordering is not None and self.ordering < 1:
            raise ValidationError({"ordering": _("Ordering must be 1 or greater.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def display_name(self):
        language = translation.get_language() or "ar"
        if language == "ar":
            return self.name_ar or self.name_en or str(self.ordering)
        return self.name_en or self.name_ar or str(self.ordering)


class Course(models.Model):
    name = models.CharField(max_length=255, null=False)
    description = models.TextField(null=True)
    instructor = models.CharField(max_length=255, null=True)
    level = models.ForeignKey(Level, on_delete=models.PROTECT, related_name="courses")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "level"],
                name="course_unique_name_level",
            ),
        ]
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="course_name_trgm_idx"),
            GinIndex(OpClass(SearchNormalize("instructor"), name="gin_trgm_ops"), name="course_instr_trgm_idx"),
        ]

    def __str__(self):
        return f"Course : {self.name} in level : {self.level.ordering}"

    # -- Instance methods -------------------------------------------
    def serialize_pagination(self):
        """Course table row projection, including annotated content counts.

        The counts come from the dashboard queryset's distinct annotations; a
        caller that paginates courses must supply them (no per-row queries).
        """
        return {
            "id": self.pk,
            "level": self.level.display_name,
            "rows": [
                self.name,
                self.description,
                self.level.display_name,
                self.instructor,
                getattr(self, "offering_count", 0),
                getattr(self, "lesson_count", 0),
                getattr(self, "quiz_count", 0),
            ],
            "url": reverse_lazy("course-view", args=[self.pk,]),
        }

    @staticmethod
    def get_columns():
            return [_("Name"), _("Description"), _("Level"), _("Instructor")]

    def fetch_quizzes(self, user):
        return Quiz.objects.filter(course_offering__course=self)


class AcademicYearLevel(models.Model):
    academic_year = models.ForeignKey("AcademicYear", on_delete=models.CASCADE, related_name="level_links")
    level = models.ForeignKey(Level, on_delete=models.PROTECT, related_name="year_links")
    meeting_weekdays = models.JSONField(default=default_meeting_weekdays)

    class Meta:
        unique_together = [("academic_year", "level")]
        ordering = ["academic_year__ordering", "level__ordering"]
        verbose_name = _("Academic Year Level")
        verbose_name_plural = _("Academic Year Levels")

    def __str__(self):
        return f"{self.academic_year.name} -> {self.level.display_name}"

    def clean(self):
        super().clean()
        if not isinstance(self.meeting_weekdays, list):
            raise ValidationError({"meeting_weekdays": _("Meeting weekdays must be a list.")})
        if any(not isinstance(day, int) or isinstance(day, bool) or day < 0 or day > 6 for day in self.meeting_weekdays):
            raise ValidationError({"meeting_weekdays": _("Meeting weekdays must be unique values from 0 through 6.")})
        if len(self.meeting_weekdays) != len(set(self.meeting_weekdays)):
            raise ValidationError({"meeting_weekdays": _("Meeting weekdays must not repeat.")})


class AcademicPayment(models.Model):
    """The receipt for one student's academic-year-level payment."""

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="academic_payments")
    academic_year_level = models.ForeignKey(
        AcademicYearLevel,
        on_delete=models.PROTECT,
        related_name="academic_payments",
    )
    receipt_key = models.CharField(max_length=500)
    receipt_preview_key = models.CharField(max_length=500, null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-uploaded_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "academic_year_level"],
                name="academic_payment_student_unique",
            ),
        ]

    def __str__(self):
        return f"{self.student.username} - {self.academic_year_level}"


class AcademicYearLevelMeeting(models.Model):
    academic_year_level = models.ForeignKey(
        AcademicYearLevel,
        on_delete=models.CASCADE,
        related_name="calendar_meetings",
    )
    meeting_date = models.DateField()
    course_offering = models.ForeignKey(
        "CourseOffering",
        on_delete=models.PROTECT,
        related_name="calendar_meetings",
    )

    class Meta:
        ordering = ["meeting_date", "academic_year_level__level__ordering"]
        constraints = [
            models.UniqueConstraint(
                fields=["academic_year_level", "meeting_date"],
                name="academic_scope_meeting_date_unique",
            ),
        ]

    def __str__(self):
        return f"{self.academic_year_level} - {self.course_offering.course.name}"

    def clean(self):
        super().clean()
        academic_year = self.academic_year_level.academic_year
        if not academic_year.starts_on <= self.meeting_date <= academic_year.ends_on:
            raise ValidationError({"meeting_date": _("Meeting date must be inside the academic year.")})
        if self.meeting_date.weekday() not in (self.academic_year_level.meeting_weekdays or []):
            raise ValidationError({"meeting_date": _("Meeting date must use one of this level's locked meeting days.")})
        if self.course_offering.academic_year_level_id != self.academic_year_level_id:
            raise ValidationError({"course_offering": _("Course offering must belong to the selected academic scope.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class AcademicYear(models.Model):
    name = models.CharField(max_length=20, unique=True)
    levels = models.ManyToManyField(Level, through=AcademicYearLevel, related_name="academic_years")
    starts_on = models.DateField()
    ends_on = models.DateField()
    is_active = models.BooleanField(default=False)
    ordering = models.PositiveIntegerField(unique=True)
    graduation_level = models.ForeignKey(
        Level,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="graduation_years",
        help_text=_("The level whose completion opens the graduation gallery for this year."),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ordering"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_on__gt=models.F("starts_on")),
                name="academic_year_ends_after_starts",
            ),
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="academic_year_one_active",
            ),
        ]
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="academic_year_name_trgm_idx"),
        ]

    def __str__(self):
        return f"{self.name}"

    def level_display(self):
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("levels")
        levels = sorted(prefetched, key=lambda level: level.ordering) if prefetched is not None else self.levels.order_by("ordering")
        return " / ".join(lvl.display_name for lvl in levels) if levels else ""

    def clean(self):
        super().clean()
        if self.starts_on and self.ends_on and self.ends_on <= self.starts_on:
            raise ValidationError({"ends_on": _("End date must be after start date.")})

        if self.is_active:
            current_years = AcademicYear.objects.filter(is_active=True)
            if self.pk:
                current_years = current_years.exclude(pk=self.pk)
            if current_years.exists():
                raise ValidationError({"is_active": _("Only one academic year can be active at a time.")})


class CourseOffering(models.Model):
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="offerings")
    academic_year_level = models.ForeignKey(AcademicYearLevel, on_delete=models.PROTECT, related_name="course_offerings")
    instructor = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=PublicationStatus.choices,
        default=PublicationStatus.DRAFT,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-academic_year_level__academic_year__starts_on", "course__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "academic_year_level"],
                name="course_offering_unique_course_year_level",
            ),
        ]
        indexes = [
            GinIndex(OpClass(SearchNormalize("instructor"), name="gin_trgm_ops"), name="offering_instr_trgm_idx"),
        ]

    def __str__(self):
        return f"{self.course.name} @ {self.academic_year_level}"

    def clean(self):
        super().clean()
        if self.course_id and self.academic_year_level_id:
            if self.course.level_id != self.academic_year_level.level_id:
                raise ValidationError({"course": _("Course level must match the academic-year level.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class Enrollment(models.Model):
    class Type(models.TextChoices):
        NORMAL = "normal", _("Normal")
        REPEAT = "repeat", _("Repeat")
        REMEDIAL = "remedial", _("Remedial")
        MANUAL = "manual", _("Manual")

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        INACTIVE = "inactive", _("Inactive")
        COMPLETED = "completed", _("Completed")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="enrollments")
    academic_year_level = models.ForeignKey(AcademicYearLevel, on_delete=models.PROTECT, related_name="enrollments")
    course_offering = models.ForeignKey(
        CourseOffering,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="enrollments",
    )
    enrollment_type = models.CharField(max_length=20, choices=Type.choices, default=Type.NORMAL)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    enrolled_at = models.DateTimeField(auto_now_add=True)
    enrolled_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_enrollments",
    )

    class Meta:
        ordering = ["-enrolled_at"]
        indexes = [
            models.Index(
                fields=["academic_year_level", "enrollment_type", "course_offering"],
                name="enrollment_scope_type_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(enrollment_type="normal", course_offering__isnull=True)
                    | models.Q(
                        enrollment_type__in=["repeat", "remedial", "manual"],
                        course_offering__isnull=False,
                    )
                ),
                name="enrollment_target_matches_type",
            ),
            models.UniqueConstraint(
                fields=["student", "academic_year_level"],
                condition=models.Q(course_offering__isnull=True),
                name="enrollment_unique_full_year",
            ),
            models.UniqueConstraint(
                fields=["student", "course_offering"],
                condition=models.Q(course_offering__isnull=False),
                name="enrollment_unique_course_offering",
            ),
        ]

    def __str__(self):
        target = self.course_offering or self.academic_year_level
        return f"{self.student.username} -> {target} ({self.enrollment_type})"

    def clean(self):
        super().clean()
        if self.course_offering_id and self.academic_year_level_id:
            if self.course_offering.academic_year_level_id != self.academic_year_level_id:
                raise ValidationError(_("Course offering must belong to the enrollment scope."))
        if self.course_offering_id:
            if self.enrollment_type == self.Type.NORMAL:
                raise ValidationError({"enrollment_type": _("Normal enrollment grants the full academic year.")})
        elif self.enrollment_type != self.Type.NORMAL:
            raise ValidationError({"course_offering": _("This enrollment type requires a course offering.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


QUIZ_TYPE_CODES = frozenset({"weekly", "final"})


class QuizType(models.Model):
    code = models.SlugField(unique=True)
    name_en = models.CharField(max_length=255)
    name_ar = models.CharField(max_length=255)

    class Meta:
        indexes = [
            GinIndex(OpClass(SearchNormalize("name_en"), name="gin_trgm_ops"), name="quiz_type_name_en_idx"),
            GinIndex(OpClass(SearchNormalize("name_ar"), name="gin_trgm_ops"), name="quiz_type_name_ar_idx"),
        ]

    def clean(self):
        super().clean()
        if self.code not in QUIZ_TYPE_CODES:
            raise ValidationError({"code": _("Quiz type must be weekly or final.")})

    def __str__(self):
        return self.name_en or self.code


class PromotionFormula(models.Model):
    academic_year_level = models.ForeignKey(
        AcademicYearLevel,
        on_delete=models.PROTECT,
        related_name="promotion_formulas",
    )
    course_offering = models.ForeignKey(
        "CourseOffering",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="promotion_formulas",
    )
    overall_pass_percent = models.DecimalField(max_digits=5, decimal_places=2)
    evaluation_starts_on = models.DateField()
    evaluation_ends_on = models.DateField()
    failed_courses_repeat_threshold = models.PositiveIntegerField(default=3)
    created_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="created_promotion_formulas"
    )
    updated_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="updated_promotion_formulas"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["academic_year_level"],
                condition=models.Q(course_offering__isnull=True),
                name="promotion_formula_one_all_courses",
            ),
            models.UniqueConstraint(
                fields=["academic_year_level", "course_offering"],
                condition=models.Q(course_offering__isnull=False),
                name="promotion_formula_unique_offering",
            ),
        ]

    def clean(self):
        super().clean()
        if not 0 <= self.overall_pass_percent <= 100:
            raise ValidationError({"overall_pass_percent": _("Percentage must be between 0 and 100.")})
        if self.failed_courses_repeat_threshold < 1:
            raise ValidationError({"failed_courses_repeat_threshold": _("The repeat threshold must be at least 1.")})
        if self.course_offering_id and self.academic_year_level_id:
            if self.course_offering.academic_year_level_id != self.academic_year_level_id:
                raise ValidationError({"course_offering": _("Course offering must belong to the selected academic scope.")})
        if self.academic_year_level_id and self.evaluation_starts_on and self.evaluation_ends_on:
            year = self.academic_year_level.academic_year
            if self.evaluation_ends_on < self.evaluation_starts_on:
                raise ValidationError({"evaluation_ends_on": _("Evaluation end date must not be before the start date.")})
            if not year.starts_on <= self.evaluation_starts_on <= year.ends_on:
                raise ValidationError({"evaluation_starts_on": _("Evaluation start date must be inside the academic year.")})
            if not year.starts_on <= self.evaluation_ends_on <= year.ends_on:
                raise ValidationError({"evaluation_ends_on": _("Evaluation end date must be inside the academic year.")})
            if self.evaluation_ends_on > min(timezone.localdate(), year.ends_on):
                raise ValidationError({"evaluation_ends_on": _("Evaluation end date cannot be in the future.")})


class PromotionRule(models.Model):
    class Metric(models.TextChoices):
        QUIZ = "quiz", _("Quiz")
        ATTENDANCE = "attendance", _("Attendance")

    formula = models.ForeignKey(PromotionFormula, on_delete=models.CASCADE, related_name="rules")
    metric = models.CharField(max_length=20, choices=Metric.choices)
    quiz_type = models.ForeignKey(
        QuizType,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="promotion_rules",
    )
    weight_percent = models.DecimalField(max_digits=5, decimal_places=2)
    minimum_percent = models.DecimalField(max_digits=5, decimal_places=2)
    ordering = models.PositiveIntegerField()

    class Meta:
        ordering = ["ordering"]
        constraints = [
            models.UniqueConstraint(
                fields=["formula", "ordering"],
                name="promotion_rule_unique_ordering",
            ),
            models.UniqueConstraint(
                fields=["formula"],
                condition=models.Q(metric="attendance"),
                name="promotion_formula_one_attendance_rule",
            ),
            models.UniqueConstraint(
                fields=["formula", "quiz_type"],
                condition=models.Q(metric="quiz", quiz_type__isnull=False),
                name="promotion_formula_unique_quiz_type_rule",
            ),
        ]

    def clean(self):
        super().clean()
        for field in ("weight_percent", "minimum_percent"):
            value = getattr(self, field)
            if not 0 <= value <= 100:
                raise ValidationError({field: _("Percentage must be between 0 and 100.")})
        if self.metric == self.Metric.ATTENDANCE and self.quiz_type_id:
            raise ValidationError({"quiz_type": _("Attendance rules cannot select a quiz type.")})


class EvaluationResult(models.Model):
    class Status(models.TextChoices):
        PASS = "pass", _("Pass")
        FAIL = "fail", _("Fail")
        UNEVALUABLE = "unevaluable", _("Unevaluable")

    formula = models.ForeignKey(PromotionFormula, on_delete=models.PROTECT, related_name="results")
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.PROTECT,
        related_name="evaluation_results",
    )
    course_offering = models.ForeignKey(
        CourseOffering,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="evaluation_results",
    )
    computed_score = models.DecimalField(max_digits=6, decimal_places=2)
    computed_status = models.CharField(max_length=12, choices=Status.choices)
    final_status = models.CharField(max_length=12, choices=Status.choices)
    metric_snapshot = models.JSONField(default=dict)
    override_note = models.TextField(blank=True, default="")
    overridden_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="evaluation_overrides"
    )
    overridden_at = models.DateTimeField(null=True, blank=True)
    calculated_at = models.DateTimeField(auto_now=True)
    saved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["formula", "course_offering", "final_status"],
                name="eval_result_formula_status_idx",
            ),
            models.Index(
                fields=["enrollment", "course_offering"],
                name="eval_result_enrollment_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["formula", "enrollment", "course_offering"],
                condition=models.Q(course_offering__isnull=False),
                name="evaluation_result_unique_course",
            ),
            models.UniqueConstraint(
                fields=["formula", "enrollment"],
                condition=models.Q(course_offering__isnull=True),
                name="evaluation_result_unique_aggregate",
            ),
        ]

    def clean(self):
        super().clean()
        if self.course_offering_id:
            if self.course_offering.academic_year_level_id != self.formula.academic_year_level_id:
                raise ValidationError(_("Evaluation offering must belong to the formula scope."))
            if self.formula.course_offering_id and self.course_offering_id != self.formula.course_offering_id:
                raise ValidationError(_("Evaluation offering does not match the formula offering."))
        elif self.formula.course_offering_id:
            raise ValidationError(_("A course-specific formula requires a course result."))
        if self.computed_status not in self.Status.values or self.final_status not in self.Status.values:
            raise ValidationError(_("Invalid evaluation result status."))


class HistoricalAcademicSummary(models.Model):
    """Reviewed academic outcome imported when the source year has no LMS exams."""

    class Outcome(models.TextChoices):
        PENDING_REVIEW = "pending_review", _("Pending review")
        COMPLETED = "completed", _("Completed")
        PASSED = "passed", _("Passed")
        PARTIAL = "partial", _("Partial success")
        FAILED = "failed", _("Failed")

    student = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="historical_academic_summaries",
    )
    academic_year_level = models.ForeignKey(
        AcademicYearLevel,
        on_delete=models.PROTECT,
        related_name="historical_summaries",
    )
    source_key = models.CharField(max_length=255, unique=True)
    source_name = models.CharField(max_length=255)
    source_file = models.CharField(max_length=255, blank=True, default="")
    source_row = models.PositiveIntegerField(null=True, blank=True)
    outcome = models.CharField(
        max_length=20,
        choices=Outcome.choices,
        default=Outcome.PENDING_REVIEW,
    )
    notes = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_historical_summaries",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    certificate_eligible = models.BooleanField(default=False)

    promoted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "academic_year_level"],
                name="historical_summary_student_scope_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["academic_year_level", "outcome"], name="hist_summary_scope_outcome_idx"),
            models.Index(fields=["outcome", "promoted_at"], name="hist_summary_outcome_idx"),
            GinIndex(OpClass(SearchNormalize("source_name"), name="gin_trgm_ops"), name="hist_source_name_trgm_idx"),
        ]

    def __str__(self):
        return f"{self.student.username} - {self.academic_year_level}"


class PromotionHistory(models.Model):
    class Method(models.TextChoices):
        SYSTEM = "system", _("System")
        MANUAL_HISTORICAL = "manual_historical", _("Manual historical")

    evaluation_result = models.OneToOneField(
        EvaluationResult,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="promotion_history",
    )
    historical_summary = models.OneToOneField(
        HistoricalAcademicSummary,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="promotion_history",
    )
    source_enrollment = models.ForeignKey(
        Enrollment, on_delete=models.PROTECT, related_name="source_promotion_history"
    )
    destination_enrollment = models.ForeignKey(
        Enrollment, on_delete=models.PROTECT, null=True, blank=True, related_name="destination_promotion_history"
    )
    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name="promotion_history")
    source_year_level = models.ForeignKey(
        AcademicYearLevel, on_delete=models.PROTECT, related_name="source_promotion_history"
    )
    destination_year_level = models.ForeignKey(
        AcademicYearLevel, on_delete=models.PROTECT, null=True, blank=True, related_name="destination_promotion_history"
    )
    outcome = models.CharField(max_length=32)
    promotion_method = models.CharField(max_length=24, choices=Method.choices, default=Method.SYSTEM)
    score = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    computed_status = models.CharField(max_length=20)
    final_status = models.CharField(max_length=20)
    override_note = models.TextField(blank=True, default="")
    override_actor = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="promotion_override_history"
    )
    exceptional_offering_ids = models.JSONField(default=list)
    formula_snapshot = models.JSONField(default=dict)
    reason = models.TextField(blank=True, default="")
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="recorded_promotions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(evaluation_result__isnull=True, historical_summary__isnull=True),
                name="promotion_history_source_required",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(evaluation_result__isnull=False, historical_summary__isnull=True)
                    | models.Q(evaluation_result__isnull=True, historical_summary__isnull=False)
                ),
                name="promotion_history_one_source",
            ),
            models.CheckConstraint(
                condition=~models.Q(promotion_method="manual_historical", reason=""),
                name="promotion_history_manual_reason_required",
            ),
        ]

    def clean(self):
        super().clean()
        if self.promotion_method not in self.Method.values:
            raise ValidationError(_("Invalid promotion method."))
        if self.promotion_method == self.Method.MANUAL_HISTORICAL and not self.reason.strip():
            raise ValidationError(_("A manual historical promotion requires a reason."))


class GraduationGalleryItem(models.Model):
    """One published graduation party file inside a year+level album."""

    class Kind(models.TextChoices):
        IMAGE = "image", _("Image")
        VIDEO = "video", _("Video")

    academic_year_level = models.ForeignKey(
        AcademicYearLevel, on_delete=models.PROTECT, related_name="gallery_items"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    display_key = models.CharField(max_length=500, unique=True)
    original_key = models.CharField(max_length=500, unique=True)
    original_filename = models.CharField(max_length=255)
    byte_size = models.PositiveBigIntegerField(default=0)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="gallery_uploads"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(
                fields=["academic_year_level", "-created_at", "-id"],
                name="gallery_item_scope_created_idx",
            ),
        ]

    def __str__(self):
        return f"{self.academic_year_level} - {self.original_filename}"


class GraduationGalleryJob(models.Model):
    """Background processing record for one staged gallery upload (file or zip)."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        PROCESSING = "processing", _("Processing")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    academic_year_level = models.ForeignKey(
        AcademicYearLevel, on_delete=models.PROTECT, related_name="gallery_jobs"
    )
    staging_key = models.CharField(max_length=500)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100, blank=True, default="")
    is_zip = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    total_files = models.PositiveIntegerField(default=0)
    processed_files = models.PositiveIntegerField(default=0)
    failed_files = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="gallery_jobs"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="gallery_job_status_idx"),
        ]

    def __str__(self):
        return f"{self.original_filename} - {self.status}"


class MobileAppRelease(models.Model):
    """One published Android build served by the login-gated download page."""

    version_name = models.CharField(max_length=50)
    version_code = models.PositiveIntegerField(unique=True)
    apk_key = models.CharField(max_length=500, unique=True)
    file_size = models.PositiveBigIntegerField(default=0)
    release_notes = models.TextField(blank=True, default="")
    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="app_releases"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version_code", "-pk"]

    def __str__(self):
        return f"App {self.version_name} ({self.version_code})"


class StudentBanner(models.Model):
    """One banner strip message shown on signed-in student pages."""

    class Severity(models.TextChoices):
        CRITICAL = "critical", _("Critical")
        WARNING = "warning", _("Warning")
        INFO = "info", _("Info")

    title = models.CharField(max_length=200)
    body = models.TextField()
    severity = models.CharField(
        max_length=10,
        choices=Severity.choices,
        default=Severity.INFO,
    )
    action_label = models.CharField(max_length=80, blank=True, default="")
    action_url = models.CharField(max_length=2048, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(action_label="", action_url="")
                    | (models.Q(action_label__gt="") & models.Q(action_url__gt=""))
                ),
                name="student_banner_action_pair",
            ),
        ]
        indexes = [
            models.Index(fields=["is_active", "-created_at"], name="student_banner_active_idx"),
        ]

    def __str__(self):
        return self.title


class MigrationReviewItem(models.Model):
    class Severity(models.TextChoices):
        INFO = "info", _("Info")
        WARNING = "warning", _("Warning")
        ERROR = "error", _("Error")

    item_type = models.CharField(max_length=50)
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    message = models.TextField()
    severity = models.CharField(max_length=20, choices=Severity.choices, default=Severity.INFO)
    resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.severity}] {self.item_type}"


class AcademicHoliday(models.Model):
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.CASCADE, related_name="holidays")
    date = models.DateField()
    name = models.CharField(max_length=255)

    class Meta:
        unique_together = [("academic_year", "date")]
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="holiday_name_trgm_idx"),
        ]

    def __str__(self):
        return f"{self.name} - {self.date}"

    def save(self, *args, **kwargs):
        result = super().save(*args, **kwargs)
        content_cache.invalidate(
            "attendance-holiday", "%s:%s" % (self.academic_year_id, self.date)
        )
        return result

    def delete(self, *args, **kwargs):
        content_cache.invalidate(
            "attendance-holiday", "%s:%s" % (self.academic_year_id, self.date)
        )
        return super().delete(*args, **kwargs)


class AttendancePolicy(models.Model):
    """The single global entrance/exit window used to grade daily attendance."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    entrance_deadline = models.TimeField(default=default_attendance_entrance_deadline)
    exit_time = models.TimeField(default=default_attendance_exit_time)
    buffer_minutes = models.PositiveSmallIntegerField(default=5)
    online_full_days = models.PositiveSmallIntegerField(
        verbose_name=_("Full score within days"),
        default=7,
    )
    online_partial_days = models.PositiveSmallIntegerField(
        verbose_name=_("Partial score within days"),
        default=14,
    )
    online_partial_value = models.DecimalField(
        verbose_name=_("Partial score value"),
        max_digits=3,
        decimal_places=2,
        default=Decimal("0.50"),
    )
    live_attendance_threshold_percent = models.DecimalField(
        verbose_name=_("Live attendance threshold (%)"),
        help_text=_(
            "Minimum unique eligible watched percentage required for automatic "
            "live attendance. Leave empty to keep live attendance pending."
        ),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_policy_updates",
    )

    class Meta:
        verbose_name = _("Attendance Policy")
        verbose_name_plural = _("Attendance Policies")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(online_full_days__gte=1),
                name="attendance_online_full_days_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(online_partial_days__gte=models.F("online_full_days")),
                name="attendance_online_partial_days_order",
            ),
            models.CheckConstraint(
                condition=models.Q(online_partial_value__gte=0, online_partial_value__lte=1),
                name="attendance_online_partial_value_range",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(live_attendance_threshold_percent__isnull=True)
                    | models.Q(
                        live_attendance_threshold_percent__gte=Decimal("1"),
                        live_attendance_threshold_percent__lte=Decimal("100"),
                    )
                ),
                name="attendance_live_threshold_range",
            ),
        ]

    def __str__(self):
        return str(_("Attendance Policy"))

    def clean(self):
        super().clean()
        errors = {}
        if self.online_full_days is not None and self.online_full_days < 1:
            errors["online_full_days"] = _("Enter at least one day.")
        if (
            self.online_full_days is not None
            and self.online_partial_days is not None
            and self.online_partial_days < self.online_full_days
        ):
            errors["online_partial_days"] = _(
                "The partial score window must not be shorter than the full score window."
            )
        if (
            self.online_partial_value is not None
            and not Decimal("0.00") <= self.online_partial_value <= Decimal("1.00")
        ):
            errors["online_partial_value"] = _(
                "The partial attendance value must be between 0 and 1."
            )
        if self.live_attendance_threshold_percent is not None and not (
            Decimal("1") <= self.live_attendance_threshold_percent <= Decimal("100")
        ):
            errors["live_attendance_threshold_percent"] = _(
                "The live attendance threshold must be between 1 and 100."
            )
        if errors:
            raise ValidationError(errors)

    @classmethod
    def load(cls) -> "AttendancePolicy":
        return cls.objects.get_or_create(singleton="default")[0]

    @property
    def entrance_limit(self) -> time:
        """The first entrance instant that counts as late."""
        return (datetime.combine(date.min, self.entrance_deadline) + timedelta(minutes=self.buffer_minutes)).time()

    @property
    def exit_earliest(self) -> time:
        """The last exit instant that counts as an early departure."""
        return (datetime.combine(date.min, self.exit_time) - timedelta(minutes=self.buffer_minutes)).time()


class SignupSettings(models.Model):
    """Admin control over the public signup form: title, open/close, intake scope."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    is_open = models.BooleanField(default=True)
    title_en = models.CharField(max_length=200, blank=True, default="")
    title_ar = models.CharField(max_length=200, blank=True, default="")
    subtitle_en = models.CharField(max_length=500, blank=True, default="")
    subtitle_ar = models.CharField(max_length=500, blank=True, default="")
    closed_title_en = models.CharField(max_length=200, blank=True, default="")
    closed_title_ar = models.CharField(max_length=200, blank=True, default="")
    closed_message_en = models.TextField(blank=True, default="")
    closed_message_ar = models.TextField(blank=True, default="")
    intake_scope = models.ForeignKey(
        "AcademicYearLevel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="signup_intake_settings",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="signup_settings_updates",
    )

    class Meta:
        verbose_name = _("Signup Settings")
        verbose_name_plural = _("Signup Settings")

    def __str__(self):
        return str(_("Signup Settings"))

    @classmethod
    def load(cls) -> "SignupSettings":
        return cls.objects.get_or_create(singleton="default")[0]


class StudentExperienceSettings(models.Model):
    """Global default for the authenticated student experience rollout."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    mode = models.CharField(
        max_length=10,
        choices=StudentMode.choices,
        default=StudentMode.LEGACY,
    )
    force_all = models.BooleanField(
        default=False,
        help_text=_(
            "When enabled, the selected global mode applies to every student "
            "account and per-account overrides are ignored."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_experience_updates",
    )

    class Meta:
        verbose_name = _("Student Experience Settings")
        verbose_name_plural = _("Student Experience Settings")

    def __str__(self):
        return str(_("Student Experience Settings"))

    @classmethod
    def load(cls) -> "StudentExperienceSettings":
        row, _ = cls.objects.get_or_create(
            singleton="default",
            defaults={"mode": StudentMode.LEGACY},
        )
        return row

    def save(self, *args, **kwargs):
        result = super().save(*args, **kwargs)
        transaction.on_commit(invalidate_student_experience_mode_cache)
        return result


MAX_EXAM_REMINDER_OFFSETS = 5


def parse_exam_reminder_offsets(value: object) -> list[int]:
    """Parse "24, 2" into unique descending hour offsets (1..720, at most 5)."""
    if isinstance(value, (list, tuple)):
        parts = [str(part) for part in value]
    else:
        parts = str(value or "").split(",")
    offsets: list[int] = []
    for part in parts:
        text = part.strip()
        if not text:
            continue
        if not text.isdigit():
            raise ValueError(_("Each reminder offset must be a whole number of hours."))
        hours = int(text)
        if not 1 <= hours <= 720:
            raise ValueError(_("Reminder offsets must be between 1 and 720 hours."))
        if hours not in offsets:
            offsets.append(hours)
    if not offsets or len(offsets) > MAX_EXAM_REMINDER_OFFSETS:
        raise ValueError(_("Use between 1 and 5 reminder offsets."))
    return sorted(offsets, reverse=True)


class QuizSettings(models.Model):
    """Institute-wide quiz submission and answer-release policy."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    release_answers_to_unsolved = models.BooleanField(
        default=False,
        help_text=_(
            "When enabled, a student who did not submit a quiz can review its "
            "correct answers after the quiz closes."
        ),
    )
    require_all_answers = models.BooleanField(
        default=True,
        help_text=_(
            "When enabled, students must answer every question before submitting. "
            "Timed attempts still submit automatically at the deadline."
        ),
    )
    exam_reminders_enabled = models.BooleanField(
        default=True,
        help_text=_(
            "Send web push and Telegram reminders to students who have not taken "
            "an exam before it closes."
        ),
    )
    exam_reminder_offsets = models.CharField(
        max_length=64,
        default="24, 2",
        help_text=_(
            "Hours before the exam closes, separated by commas, for example "
            "\"24, 2\". Each offset sends one reminder, up to five offsets."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quiz_settings_updates",
    )

    class Meta:
        verbose_name = _("Quiz Settings")
        verbose_name_plural = _("Quiz Settings")

    def __str__(self):
        return str(_("Quiz Settings"))

    def clean(self):
        super().clean()
        try:
            self.exam_reminder_offsets = ", ".join(
                str(hours) for hours in parse_exam_reminder_offsets(self.exam_reminder_offsets)
            )
        except ValueError as exc:
            raise ValidationError({"exam_reminder_offsets": str(exc)}) from None

    @classmethod
    def load(cls) -> "QuizSettings":
        return cls.objects.get_or_create(singleton="default")[0]


class AttendanceRecord(models.Model):
    class Action(models.TextChoices):
        ENTRANCE = "entrance", _("Entrance")
        EXIT = "exit", _("Exit")

    class Source(models.TextChoices):
        SCAN = "scan", _("Scan")
        AUTO = "auto", _("Auto reconciliation")
        MANUAL = "manual", _("Manual reconciliation")

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="attendance_records")
    course_offering = models.ForeignKey(
        CourseOffering,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="attendance_records",
    )
    attendance_date = models.DateField()
    action = models.CharField(max_length=10, choices=Action.choices)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.SCAN)
    scanned_at = models.DateTimeField(auto_now_add=True)
    scanned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="scanned_records")
    corrected_at = models.DateTimeField(null=True, blank=True)
    corrected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="corrected_records")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["student", "course_offering", "attendance_date", "action"],
                name="attendance_unique_student_offering_date_action",
            ),
            models.UniqueConstraint(
                fields=["student", "attendance_date", "action"],
                condition=models.Q(course_offering__isnull=True),
                name="attendance_unique_student_unassigned_date_action",
            ),
        ]
        indexes = [
            models.Index(
                fields=["course_offering", "attendance_date"],
                name="attendance_offering_date_idx",
            ),
            models.Index(
                fields=["student", "course_offering", "attendance_date"],
                name="attendance_student_off_idx",
            ),
            # Date-only reads (today's counters, daily reconciliation) have no
            # leading date column in the two indexes above.
            models.Index(
                fields=["attendance_date", "action"],
                name="attendance_date_action_idx",
            ),
        ]

    def __str__(self):
        return f"{self.student.username} {self.action} on {self.attendance_date}"

    def clean(self):
        super().clean()
        if self.course_offering_id and self.attendance_date:
            year = self.course_offering.academic_year_level.academic_year
            if not year.starts_on <= self.attendance_date <= year.ends_on:
                raise ValidationError({"attendance_date": _("Attendance date must be inside the academic year.")})


class ViewingSession(models.Model):
    class AccessChannel(models.TextChoices):
        WEB = "web", _("Web")
        MOBILE = "mobile", _("Mobile")

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="viewing_sessions")
    lesson = models.ForeignKey("Lesson", on_delete=models.PROTECT, related_name="viewing_sessions")
    mobile_session = models.ForeignKey(
        StudentMobileSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="viewing_sessions",
    )
    access_channel = models.CharField(
        max_length=12,
        choices=AccessChannel.choices,
        default=AccessChannel.WEB,
    )
    part_id = models.CharField(max_length=100)
    started_at = models.DateTimeField(null=True, blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)
    edge_earned_seconds_consumed = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    # Highest playback speed this session reported, clamped to 1.00-2.00. The
    # budget is earned at this rate, so a 1x viewer earns exactly what they
    # watch instead of banking a 2x surplus.
    edge_credit_rate = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal("1.00"),
    )
    activity_cursor_at = models.DateTimeField(null=True, blank=True)
    last_payload_digest = models.CharField(max_length=64, blank=True, default="")
    last_acknowledgement = models.JSONField(default=dict, blank=True)
    # Exact manifest object key of the file the session was opened for. Paired
    # video/audio share a part_id but can have different segment timelines, so
    # progress verification must read the played file's own playlist.
    media_key = models.CharField(max_length=500, blank=True, default="")
    session_id = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    last_heartbeat = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)
    heartbeat_sequence = models.PositiveIntegerField(default=0)
    watch_session = models.ForeignKey(
        "LectureWatchSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="viewing_sessions",
    )

    class Meta:
        indexes = [
            models.Index(fields=["expires_at"], name="vs_expiry_idx"),
            models.Index(
                fields=["superseded_at"],
                condition=models.Q(superseded_at__isnull=False),
                name="vs_superseded_idx",
            ),
            models.Index(
                fields=["ended_at"],
                condition=models.Q(ended_at__isnull=False),
                name="vs_ended_idx",
            ),
            models.Index(
                fields=["student", "lesson", "part_id", "expires_at"],
                condition=models.Q(
                    started_at__isnull=False,
                    superseded_at__isnull=True,
                    ended_at__isnull=True,
                ),
                name="vs_open_progress_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(edge_earned_seconds_consumed__gte=0),
                name="vs_edge_earned_nonneg",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(access_channel="web", mobile_session__isnull=True)
                    | models.Q(access_channel="mobile", mobile_session__isnull=False)
                ),
                name="viewing_session_channel_binding",
            ),
        ]

    def __str__(self):
        return f"{self.student.username} - {self.lesson.name} part {self.part_id}"


class LectureProgressEvent(models.Model):
    class EventType(models.TextChoices):
        STARTED = "started", _("Started")
        ACTIVITY = "activity", _("Activity")
        PROGRESS = "progress", _("Progress changed")
        COMPLETED = "completed", _("80% completed")
        ENDED = "ended", _("Ended")

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="lecture_progress_events")
    lesson = models.ForeignKey("Lesson", on_delete=models.PROTECT, related_name="lecture_progress_events")
    viewing_session = models.ForeignKey(
        ViewingSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="progress_events",
    )
    part_id = models.CharField(max_length=100)
    event_type = models.CharField(max_length=16, choices=EventType.choices)
    occurred_at = models.DateTimeField(default=timezone.now)
    bucket_start = models.DateTimeField(null=True, blank=True)
    percent = models.PositiveSmallIntegerField(default=0)
    unique_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [
            models.Index(
                fields=["student", "lesson", "part_id", "occurred_at"],
                name="lecture_event_timeline_idx",
            ),
            models.Index(
                fields=["event_type", "occurred_at"],
                name="lecture_event_type_time_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["viewing_session", "event_type"],
                condition=models.Q(event_type__in=["started", "ended"]),
                name="lecture_event_session_boundary_uniq",
            ),
            models.UniqueConstraint(
                fields=["student", "lesson", "part_id", "event_type"],
                condition=models.Q(event_type="completed"),
                name="lecture_event_completion_uniq",
            ),
            models.UniqueConstraint(
                fields=["viewing_session", "event_type", "bucket_start"],
                condition=models.Q(event_type="activity"),
                name="lecture_event_activity_bucket_uniq",
            ),
        ]
        ordering = ["occurred_at", "pk"]

    def __str__(self):
        return f"{self.student.username} - {self.lesson.name} part {self.part_id}: {self.get_event_type_display()}"


class LectureProgress(models.Model):
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="lecture_progress")
    lesson = models.ForeignKey("Lesson", on_delete=models.PROTECT, related_name="lecture_progress")
    part_id = models.CharField(max_length=100)
    merged_ranges = models.JSONField(default=list)
    unique_seconds = models.PositiveIntegerField(default=0)
    # Furthest verified playback point for this exact lesson part. Video and
    # audio links that share a part_id share this row, so resuming either one
    # continues from the same second.
    last_position_seconds = models.PositiveIntegerField(default=0)
    percent = models.PositiveSmallIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    activity_tracking_started_at = models.DateTimeField(default=timezone.now, editable=False)
    activity_history_incomplete = models.BooleanField(default=False, editable=False)
    edge_slack_remaining_seconds = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal("60.00"),
    )

    class Meta:
        unique_together = [("student", "lesson", "part_id")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(edge_slack_remaining_seconds__gte=0),
                name="lecture_edge_slack_nonneg",
            ),
        ]

    def __str__(self):
        return f"{self.student.username} - {self.lesson.name} part {self.part_id}: {self.percent}%"


class LectureWatchSession(models.Model):
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="lecture_watch_sessions")
    lesson = models.ForeignKey("Lesson", on_delete=models.PROTECT, related_name="lecture_watch_sessions")
    part_id = models.CharField(max_length=100)
    started_at = models.DateTimeField()
    last_active_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    active_watch_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["started_at", "pk"]
        indexes = [
            models.Index(
                fields=["student", "lesson", "part_id", "started_at"],
                name="lecture_watch_timeline_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "lesson", "part_id"],
                condition=models.Q(ended_at__isnull=True),
                name="lecture_watch_one_open_uniq",
            ),
        ]


class LectureWatchDay(models.Model):
    watch_session = models.ForeignKey(
        LectureWatchSession,
        on_delete=models.CASCADE,
        related_name="days",
    )
    study_date = models.DateField()
    active_watch_seconds = models.PositiveIntegerField(default=0)
    progress_start_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    progress_end_percent = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["study_date", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["watch_session", "study_date"],
                name="lecture_watch_day_unique",
            ),
        ]


class Lesson(models.Model):
    name = models.CharField(max_length=255, null=False)
    description = models.TextField(null=True, blank=True)
    links = models.TextField() # Null must be false
    course_offering = models.ForeignKey(
        CourseOffering,
        on_delete=models.PROTECT,
        related_name="lessons",
    )
    status = models.CharField(
        max_length=20,
        choices=PublicationStatus.choices,
        default=PublicationStatus.DRAFT,
    )
    opening_date = models.DateTimeField(null=True, blank=True)
    created_date = models.DateField(null=False, default=date.today)
    updated_date = models.DateField(null=False, auto_now=True)
    publication_event_version = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="lesson_name_trgm_idx"),
        ]

    def __str__(self):
        return f"{self.name} for course : {self.course_offering.course.name}"

    def clean(self):
        super().clean()
    def save(self, *args, **kwargs):
        self.full_clean()
        result = super().save(*args, **kwargs)
        if self.course_offering_id:
            content_cache.invalidate("offering-lessons", self.course_offering_id)
        content_cache.invalidate("lessons", self.pk)
        return result

    def delete(self, *args, **kwargs):
        if self.course_offering_id:
            content_cache.invalidate("offering-lessons", self.course_offering_id)
        content_cache.invalidate("lessons", self.pk)
        return super().delete(*args, **kwargs)

    def serialize_pagination(self):
        offering = self.course_offering
        return {
            "id" : self.pk,
            "level" : offering.academic_year_level.level.display_name,
            "rows" : [
                self.name,
                offering.course.name,
                offering.academic_year_level.level.display_name,
                offering.academic_year_level.academic_year.name,
                _("Updated on %(date)s") % {'date': format_human_date(self.updated_date)},
            ],
            "url" : reverse_lazy("lesson-view", args=[self.pk,])
        }
    
    @staticmethod
    def get_columns():
        return [_("Name"), _("Course"), _("Level"), _("Academic Year"), _("Last Updated")]

    def can_access(self, user_join_date: date):
        try:
            end_range = user_join_date.replace(year=user_join_date.year + self.course_offering.course.level.ordering)
        except ValueError:
            end_range = user_join_date.replace(year=user_join_date.year + self.course_offering.course.level.ordering, day=28)
        return user_join_date <= self.created_date <= end_range

class MediaProcessingJob(models.Model):
    """Durable state for one source-file media processing job."""

    public_id = models.UUIDField(unique=True, editable=False)
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="media_processing_jobs",
    )
    requested_folder = models.CharField(max_length=1024)
    original_filename = models.CharField(max_length=255)
    output_base_name = models.CharField(max_length=255)
    source_kind = models.CharField(max_length=16)
    source_key = models.CharField(max_length=1024, unique=True)
    source_size = models.PositiveBigIntegerField()
    source_etag = models.CharField(max_length=255, blank=True, default="")
    source_sha256 = models.CharField(max_length=64, blank=True, default="")
    lesson = models.ForeignKey(
        Lesson,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="media_processing_jobs",
    )
    part_id = models.CharField(max_length=100, blank=True, default="")
    live_processing_job = models.ForeignKey(
        "LiveLectureProcessingJob",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="media_jobs",
    )
    live_part_start_ms = models.PositiveBigIntegerField(null=True, blank=True)
    live_part_end_ms = models.PositiveBigIntegerField(null=True, blank=True)
    # Worker instance that claimed the current attempt (container hostname by
    # default). Cleared when the job goes back to the queue, so a redeploy can
    # prove which jobs the previous container owned instead of guessing from
    # heartbeat age alone.
    worker_id = models.CharField(max_length=128, blank=True, default="")
    # Worker releases (redeploy, crash recovery) recorded for this job. They
    # are not processing failures, so they do not consume MAX_MEDIA_ATTEMPTS.
    interrupted_count = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        max_length=24,
        choices=MediaProcessingStatus.choices,
        default=MediaProcessingStatus.AWAITING_UPLOAD,
    )
    phase = models.CharField(
        max_length=24,
        choices=MediaProcessingPhase.choices,
        default=MediaProcessingPhase.UPLOAD,
    )
    progress = models.PositiveSmallIntegerField(default=0)
    attempt_count = models.PositiveIntegerField(default=0)
    error_code = models.CharField(max_length=80, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    failure_history = models.JSONField(default=list)
    output_keys = models.JSONField(default=list)
    manifest_key = models.CharField(max_length=1024, blank=True, default="")
    audio_manifest_key = models.CharField(max_length=1024, blank=True, default="")
    download_key = models.CharField(max_length=1024, blank=True, default="")
    attachment_status = models.CharField(
        max_length=20,
        choices=MediaAttachmentStatus.choices,
        default=MediaAttachmentStatus.NOT_REQUESTED,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    source_acknowledged_at = models.DateTimeField(null=True, blank=True)
    source_upload_url_expires_at = models.DateTimeField(null=True, blank=True)
    upload_ack_deadline_at = models.DateTimeField()
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_dispatched_at = models.DateTimeField(null=True, blank=True)
    staging_deleted_at = models.DateTimeField(null=True, blank=True)
    staging_expires_at = models.DateTimeField(null=True, blank=True)
    stop_requested_at = models.DateTimeField(null=True, blank=True)
    cancel_acknowledged_at = models.DateTimeField(null=True, blank=True)
    cleanup_status = models.CharField(
        max_length=16,
        choices=MediaCleanupStatus.choices,
        default=MediaCleanupStatus.NOT_REQUESTED,
    )
    cleanup_requested_at = models.DateTimeField(null=True, blank=True)
    cleanup_not_before = models.DateTimeField(null=True, blank=True)
    cleanup_last_dispatched_at = models.DateTimeField(null=True, blank=True)
    cleanup_started_at = models.DateTimeField(null=True, blank=True)
    cleanup_finished_at = models.DateTimeField(null=True, blank=True)
    cleanup_attempt_count = models.PositiveSmallIntegerField(default=0)
    cleanup_preserved_keys = models.JSONField(default=list)
    cleanup_result = models.JSONField(default=dict)
    cleanup_group_ids = models.JSONField(default=list)

    class Meta:
        indexes = [
            models.Index(
                fields=["status", "last_dispatched_at"],
                name="media_job_status_dispatch_idx",
            ),
            models.Index(
                fields=["status", "last_heartbeat_at"],
                name="media_job_status_heartbeat_idx",
            ),
            models.Index(
                fields=["status", "upload_ack_deadline_at"],
                name="media_job_status_upload_idx",
            ),
            models.Index(
                fields=["created_by", "created_at"],
                name="media_job_creator_created_idx",
            ),
            models.Index(
                fields=["lesson", "attachment_status"],
                name="media_job_lesson_attach_idx",
            ),
            models.Index(
                fields=["cleanup_status", "cleanup_last_dispatched_at"],
                name="media_cleanup_dispatch_idx",
            ),
            models.Index(
                fields=["cleanup_status", "cleanup_started_at"],
                name="media_cleanup_state_start_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["live_processing_job", "part_id"],
                condition=Q(live_processing_job__isnull=False),
                name="live_media_job_part_uniq",
            ),
            models.CheckConstraint(
                condition=(
                    Q(live_part_start_ms__isnull=True, live_part_end_ms__isnull=True)
                    | Q(live_part_start_ms__isnull=False, live_part_end_ms__gt=F("live_part_start_ms"))
                ),
                name="live_media_job_interval_valid",
            ),
        ]
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.original_filename} ({self.public_id})"


class Quiz(models.Model):
    name = models.CharField(max_length=64)
    quiz_type = models.ForeignKey(
        QuizType,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quizzes",
    )
    course_offering = models.ForeignKey(
        CourseOffering,
        on_delete=models.PROTECT,
        related_name="quizzes",
    )
    status = models.CharField(
        max_length=20,
        choices=PublicationStatus.choices,
        default=PublicationStatus.DRAFT,
    )
    total_grade = models.PositiveSmallIntegerField(default=50)
    opening_date = models.DateTimeField(default=now)
    closing_date = models.DateTimeField(default=now)
    duration_minutes = models.PositiveIntegerField(default=0)
    reminders_enabled = models.BooleanField(
        default=True,
        help_text=_("Send reminder notifications before this exam closes."),
    )
    publication_event_version = models.PositiveIntegerField(default=1, editable=False)
    created_date = models.DateField(auto_now=True)

    class Meta:
        indexes = [
            GinIndex(OpClass(SearchNormalize("name"), name="gin_trgm_ops"), name="quiz_name_trgm_idx"),
        ]

    def __str__(self):
        return f"Quiz {self.name}"

    def clean(self):
        super().clean()
        if self.opening_date and self.closing_date and self.closing_date <= self.opening_date:
            raise ValidationError({"closing_date": _("Closing date must be after opening date.")})
        if self.quiz_type_id and self.quiz_type and self.quiz_type.code not in QUIZ_TYPE_CODES:
            raise ValidationError({"quiz_type": _("Quiz type must be weekly or final.")})
    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def serialize(self):
        return {
            "quiz_name" : self.name,
            "selected_offering_id": self.course_offering_id,
            "selected_quiz_type_id": self.quiz_type_id,
            "opening_date" : format_application_datetime(self.opening_date, "%Y-%m-%dT%H:%M:%S"),
            "closing_date" : format_application_datetime(self.closing_date, "%Y-%m-%dT%H:%M:%S"),
            "duration_minutes": self.duration_minutes,
            "reminders_enabled": self.reminders_enabled,
        }

    def serialize_pagination(self):
        offering = self.course_offering
        return {
            "id" : self.pk,
            "level" : offering.academic_year_level.level.display_name,
            "rows" : [
                self.name,
                offering.course.name,
                offering.academic_year_level.level.display_name,
                offering.academic_year_level.academic_year.name,
                self.quiz_type.name_en if self.quiz_type else _("Unassigned"),
                self.total_grade,
                format_human_datetime(self.opening_date),
                format_human_datetime(self.closing_date),
                self.duration_minutes,
                getattr(self, "question_count", 0),
                getattr(self, "submissions_count", 0),
            ],
            "url" : reverse_lazy("quiz-view", args=[self.pk,])
        }

    @staticmethod
    def get_columns():
        return [
            _("Name"), _("Course"), _("Level"), _("Academic Year"), _("Quiz Type"),
            _("Grades"), _("Opening Date"), _("Closing Date"), _("Duration (minutes)"),
            _("Questions"), _("Submissions"),
        ]

class QuizStudentOpening(models.Model):
    quiz = models.ForeignKey(Quiz, on_delete=models.PROTECT, related_name="student_openings")
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="quiz_openings")
    opening_date = models.DateTimeField()
    closing_date = models.DateTimeField()
    granted_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="granted_quiz_openings",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["quiz", "student"],
                name="quiz_student_opening_unique",
            ),
        ]

    def clean(self):
        super().clean()
        if self.opening_date and self.closing_date and self.closing_date <= self.opening_date:
            raise ValidationError({"closing_date": _("Closing date must be after opening date.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class Question(models.Model):
    QUESTION_TYPES = [
        ("mcq", _("Multiple Choice")),
        ("written", _("Written")),
        ("complete", _("Complete")),
        ("order_events", _("Order Events")),
        ("match_related", _("Match Related"))
    ]

    STRUCTURED_QUESTION_TYPES = {"order_events", "match_related"}

    quiz = models.ForeignKey(Quiz, on_delete=models.PROTECT, related_name="questions")
    title = models.CharField(max_length=255)
    correct_answer = models.CharField(max_length=255, null=True)
    question_type = models.CharField(max_length=512, choices=QUESTION_TYPES)
    choices = models.TextField(null=True)
    config = models.JSONField(default=dict, blank=True)
    grade = models.PositiveSmallIntegerField(default=1)
    auto_grade = models.BooleanField(default=True)
    # A question removed after students answered it is kept so their saved
    # answers stay visible; every quiz-taking path excludes it and its marks
    # are excluded from totals.
    removed_at = models.DateTimeField(null=True, blank=True)

    def get_config(self):
        return self.config if isinstance(self.config, dict) else {}

    def save(self, *args, **kwargs):
        result = super().save(*args, **kwargs)
        content_cache.invalidate("quiz-questions", self.quiz_id)
        content_cache.invalidate("exam-questions", self.quiz_id)
        return result

    def delete(self, *args, **kwargs):
        content_cache.invalidate("quiz-questions", self.quiz_id)
        content_cache.invalidate("exam-questions", self.quiz_id)
        return super().delete(*args, **kwargs)

    def get_choices_list(self):
        config = self.get_config()

        if self.question_type == "mcq":
            try:
                return json.loads(self.choices) if self.choices else []
            except (TypeError, json.JSONDecodeError):
                return []

        if self.question_type == "order_events":
            return config.get("items", [])

        if self.question_type == "match_related":
            return [pair.get("left", "") for pair in config.get("pairs", []) if isinstance(pair, dict)]

        return []

    def get_correct_answer_payload(self):
        config = self.get_config()

        if self.question_type == "order_events":
            return config.get("items", [])

        if self.question_type == "match_related":
            pairs = config.get("pairs", [])
            return {
                str(pair.get("left", "")).strip(): str(pair.get("right", "")).strip()
                for pair in pairs
                if isinstance(pair, dict) and pair.get("left") is not None and pair.get("right") is not None
            }

        return self.correct_answer or ""

    @staticmethod
    def _normalize_order_events_answer(answer):
        if answer in (None, "", "-"):
            return []

        if isinstance(answer, str):
            try:
                answer = json.loads(answer)
            except (TypeError, json.JSONDecodeError):
                return [
                    segment.strip()
                    for segment in re.split(r"[|\r\n]+", answer)
                    if segment.strip()
                ]

        if isinstance(answer, dict):
            answer = answer.get("order") or answer.get("items") or answer.get("answer") or []

        if isinstance(answer, list):
            return [str(item).strip() for item in answer if str(item).strip()]

        return [str(answer).strip()]

    @staticmethod
    def _normalize_match_related_answer(answer):
        if answer in (None, "", "-"):
            return {}

        if isinstance(answer, str):
            try:
                answer = json.loads(answer)
            except (TypeError, json.JSONDecodeError):
                parsed = {}
                for line in answer.splitlines():
                    if "=" in line:
                        left, right = line.split("=", 1)
                    elif ":" in line:
                        left, right = line.split(":", 1)
                    else:
                        continue
                    left = left.strip()
                    right = right.strip()
                    if left:
                        parsed[left] = right
                return parsed

        if isinstance(answer, dict):
            return {str(key).strip(): str(value).strip() for key, value in answer.items() if str(key).strip()}

        if isinstance(answer, list):
            normalized = {}
            for pair in answer:
                if isinstance(pair, dict) and pair.get("left") is not None and pair.get("right") is not None:
                    normalized[str(pair["left"]).strip()] = str(pair["right"]).strip()
                elif isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    normalized[str(pair[0]).strip()] = str(pair[1]).strip()
            return normalized

        return {}

    def get_submitted_answer_payload(self, submitted_answer):
        if self.question_type == "order_events":
            return self._normalize_order_events_answer(submitted_answer)

        if self.question_type == "match_related":
            return self._normalize_match_related_answer(submitted_answer)

        return submitted_answer

    def get_auto_grade(self, submitted_answer):
        if not self.auto_grade:
            return 0

        if self.question_type in {"mcq", "complete"}:
            return self.grade if self.is_answer_correct(submitted_answer) else 0

        if self.question_type == "order_events":
            correct_answer = self.get_correct_answer_payload()
            submitted_items = self._normalize_order_events_answer(submitted_answer)

            if not correct_answer:
                return 0

            matched_items = sum(
                1
                for index, expected_item in enumerate(correct_answer)
                if index < len(submitted_items) and submitted_items[index] == expected_item
            )
            return max(0, min(self.grade, int(((matched_items / len(correct_answer)) * self.grade) + 0.5)))

        if self.question_type == "match_related":
            correct_answer = self.get_correct_answer_payload()
            submitted_pairs = self._normalize_match_related_answer(submitted_answer)

            if not correct_answer:
                return 0

            matched_pairs = sum(
                1 for left_item, right_item in correct_answer.items()
                if submitted_pairs.get(left_item) == right_item
            )
            return max(0, min(self.grade, int(((matched_pairs / len(correct_answer)) * self.grade) + 0.5)))

        return self.grade if self.is_answer_correct(submitted_answer) else 0

    def is_answer_correct(self, submitted_answer):
        if not self.auto_grade:
            return False

        if self.question_type in {"mcq", "complete"}:
            return str(submitted_answer).strip() == str(self.correct_answer or "").strip()

        if self.question_type == "order_events":
            return self._normalize_order_events_answer(submitted_answer) == self.get_correct_answer_payload()

        if self.question_type == "match_related":
            return self._normalize_match_related_answer(submitted_answer) == self.get_correct_answer_payload()

        return False

    def serialize(self):
        config = self.get_config()
        answer_payload = self.get_correct_answer_payload()
        return {
            "id" : self.pk,
            "name" : self.title,
            "type" : self.question_type,
            "grade" : self.grade,
            "choices" : self.get_choices_list(),
            "config" : config,
            "config_json" : json.dumps(config, ensure_ascii=False),
            "answer_payload" : answer_payload,
            "answer_payload_json" : json.dumps(answer_payload, ensure_ascii=False) if isinstance(answer_payload, (dict, list)) else (answer_payload or ""),
            "auto_grade" : self.auto_grade,
            "correct_answer" : self.correct_answer,
            "removed" : self.removed_at is not None,
        }

    def serialize_student(self):
        base = self.serialize()
        base.pop("correct_answer", None)
        base.pop("answer_payload", None)
        base.pop("answer_payload_json", None)
        base.pop("config_json", None)
        return base

class Submission(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="grades")
    question = models.ForeignKey(Question, on_delete=models.SET_NULL, related_name="submitted_answers", null=True)
    submitted_answer = models.TextField()
    grade = models.PositiveSmallIntegerField(default=0)
    is_graded = models.BooleanField(default=True)

    
    def assign_grade(self, is_graded=False, grade=0):
        if self.question is None:
            # A legacy orphan row (question deleted before archiving existed).
            # Keep it inert instead of raising AttributeError.
            self.is_graded = False
            self.grade = 0
            return
        question_grade = self.question.grade

        if is_graded:
            self.is_graded = is_graded
            self.grade = question_grade if grade > question_grade else grade

        else:
            self.is_graded = self.question.auto_grade
            if self.is_graded:
                self.grade = self.question.get_auto_grade(self.submitted_answer)
        return

    def serialize(self):
        if self.question is None:
            return {
                "id": None,
                "name": _("Removed question"),
                "type": "",
                "grade": 0,
                "choices": [],
                "config": {},
                "config_json": "{}",
                "answer_payload": "",
                "answer_payload_json": "",
                "auto_grade": False,
                "correct_answer": "",
                "removed": True,
                "submitted_answer": self.submitted_answer,
                "submitted_answer_payload": self.submitted_answer,
                "current_grade": self.grade,
                "is_graded": self.is_graded,
            }
        submitted_answer_payload = self.question.get_submitted_answer_payload(self.submitted_answer)
        return {
            "submitted_answer" : self.submitted_answer,
            "submitted_answer_payload" : submitted_answer_payload,
            "submitted_answer_payload_json" : json.dumps(submitted_answer_payload, ensure_ascii=False) if isinstance(submitted_answer_payload, (dict, list)) else (submitted_answer_payload or ""),
            "current_grade" : self.grade,
            "is_graded" : self.is_graded,
            **self.question.serialize()
        }

    class Meta:
        indexes = [
            models.Index(
                fields=["is_graded"],
                name="submission_ungraded_idx",
                condition=models.Q(is_graded=False),
            ),
        ]


class Grade(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="submitted_quizzes")
    quiz = models.ForeignKey(Quiz, on_delete=models.PROTECT, related_name="grade")
    total_grade = models.PositiveSmallIntegerField()
    submitted_at = models.DateTimeField(auto_now_add=True)  # Timestamp

    class Meta:
        unique_together = ('user', 'quiz')  # Prevent duplicate grading per user per quiz

    def serialize_pagination(self):
        return {
            "id" : self.pk,
            "rows" : [self.user.username, self.total_grade, format_human_datetime(self.submitted_at)],
            "url" : reverse_lazy("submission-user", args=[self.quiz_id, self.user_id]),
            "submission_id" : self.pk  # Add submission_id for CSV export
        }

    @staticmethod
    def get_columns():
        return [_("Name"), _("Grades"), _("Submission Date")]
    
    @staticmethod
    def get_years(quiz_id):
        year_dates = Grade.objects.filter(quiz_id=quiz_id).dates(
            "submitted_at", "year", order="DESC"
        )
        return {year_date.year for year_date in year_dates}
    
    def __str__(self):
        return f"{self.user.username} - {self.quiz.name} ({self.total_grade})"


class MobileAppUpdatePolicy(models.Model):
    """Backend-controlled force/optional update policy for one mobile platform.

    The mobile client sends its platform + native build number on every
    request (``X-App-Platform`` / ``X-App-Build``) and checks
    ``GET /api/mobile/v1/app-version/`` on launch. When ``is_enabled`` and the
    client build is below ``min_version_code`` the API answers 426 with the
    backend-assigned ``update_url`` and the client blocks until updated.
    Below ``latest_version_code`` (but at/above min) the client shows a
    dismissible optional-update prompt.
    """

    class Platform(models.TextChoices):
        ANDROID = "android", _("Android")
        IOS = "ios", _("iOS")

    platform = models.CharField(max_length=16, choices=Platform.choices, unique=True)
    is_enabled = models.BooleanField(default=True)
    min_version_code = models.PositiveIntegerField(default=0)
    latest_version_code = models.PositiveIntegerField(default=0)
    min_version_name = models.CharField(max_length=50, blank=True, default="")
    latest_version_name = models.CharField(max_length=50, blank=True, default="")
    update_url = models.CharField(max_length=2048, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="app_update_policies",
    )

    class Meta:
        verbose_name = _("Mobile App Update Policy")
        verbose_name_plural = _("Mobile App Update Policies")

    def __str__(self):
        return f"App update policy ({self.platform})"

    def clean(self):
        super().clean()
        if self.latest_version_code < self.min_version_code:
            raise ValidationError(
                {"latest_version_code": _("Latest version must be at or above the minimum version.")}
            )


class MobileDownloadPolicy(models.Model):
    """Backend-controlled master switches for mobile downloads.

    ``in_app_download_enabled`` gates saves into the app's private offline
    library (lesson books and audio kept inside the app). Previously saved
    files stay readable; only new saves are blocked.
    ``device_download_enabled`` gates exports outside the app (save-to-phone /
    share sheet for audio, gallery download-and-share).
    """

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    in_app_download_enabled = models.BooleanField(default=True)
    device_download_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="download_policy_updates",
    )

    class Meta:
        verbose_name = _("Mobile Download Policy")
        verbose_name_plural = _("Mobile Download Policies")

    def __str__(self):
        return str(_("Mobile Download Policy"))

    @classmethod
    def load(cls) -> "MobileDownloadPolicy":
        return cls.objects.get_or_create(singleton="default")[0]


class MobilePushSettings(models.Model):
    """Backend-controlled master switch for Expo mobile push delivery."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    expo_push_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mobile_push_settings_updates",
    )

    class Meta:
        verbose_name = _("Mobile Push Settings")
        verbose_name_plural = _("Mobile Push Settings")

    def __str__(self):
        return str(_("Mobile Push Settings"))

    @classmethod
    def load(cls) -> "MobilePushSettings":
        return cls.objects.get_or_create(singleton="default")[0]


class MediaGateToken(models.Model):
    """The committed current/previous token pair accepted by the media edge."""

    singleton = models.CharField(max_length=20, unique=True, default="default", editable=False)
    current_token = models.CharField(max_length=64)
    current_started_at = models.DateTimeField(default=timezone.now)
    previous_token = models.CharField(max_length=64, null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(current_token=""),
                name="media_gate_current_token_nonempty",
            ),
        ]
        verbose_name = _("Media Gate Token")
        verbose_name_plural = _("Media Gate Tokens")

    def __str__(self):
        return str(_("Media Gate Token"))

    @classmethod
    def load(cls):
        """Read the published row without creating an unpushed token."""
        return cls.objects.filter(singleton="default").first()


class QuizAnswerSnapshot(models.Model):
    quiz = models.ForeignKey(Quiz, on_delete=models.PROTECT, related_name="answer_snapshots", db_index=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    answers = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    deadline_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["quiz", "user"], name="unique_quiz_answer_snapshot")]
        indexes = [models.Index(fields=["deadline_at"], name="quiz_snapshot_deadline_idx")]


class QuizOperationJob(models.Model):
    class Kind(models.TextChoices):
        RECALCULATE = "recalculate", _("Recalculate submissions")
        RECONCILE = "reconcile", _("Reconcile snapshots")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(User, on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    selection = models.JSONField(default=dict)
    language = models.CharField(max_length=16, default="en")
    upper_pk = models.PositiveBigIntegerField()
    last_pk = models.PositiveBigIntegerField(default=0)
    total = models.PositiveIntegerField()
    processed = models.PositiveIntegerField(default=0)
    answers = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    lease_token = models.UUIDField(null=True, editable=False)
    lease_until = models.DateTimeField(null=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "lease_until"], name="quiz_job_recovery_idx")]


class AdminOperationJob(models.Model):
    """Durable status/lease record for population-sized management operations.

    This is a bounded ledger, not a workflow engine: the owning domain module
    still validates, authorizes and executes each operation. QuizOperationJob
    and the media/gallery jobs stay canonical for their own domains.
    """

    class Kind(models.TextChoices):
        FORMULA_RECALCULATION = "formula_recalculation", _("Formula recalculation")
        BULK_PROMOTION = "bulk_promotion", _("Bulk promotion")
        HISTORICAL_INTAKE = "historical_intake", _("Historical intake")
        LEGACY_USER_IMPORT = "legacy_user_import", _("Legacy user import")
        QUIZ_DETAIL_EXPORT = "quiz_detail_export", _("Quiz detail export")
        QUIZ_SUMMARY_EXPORT = "quiz_summary_export", _("Quiz summary export")
        EVALUATION_EXPORT = "evaluation_export", _("Evaluation export")
        GRADES_REPORT_EXPORT = "grades_report_export", _("Grades report export")
        GRADES_MATRIX_EXPORT = "grades_matrix_export", _("Grades matrix export")
        COURSE_COPY = "course_copy", _("Course copy")
        ATTENDANCE_RECONCILE = "attendance_reconcile", _("Attendance reconcile")
        STORAGE_RENAME = "storage_rename", _("Storage rename")
        STORAGE_DELETE = "storage_delete", _("Storage delete")
        STORAGE_USAGE_REFRESH = "storage_usage_refresh", _("Storage usage refresh")
        NOTIFICATION_REDELIVERY = "notification_redelivery", _("Notification redelivery")
        NOTIFICATION_WITHDRAWAL = "notification_withdrawal", _("Notification withdrawal")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        WAITING = "waiting", _("Waiting for delivery")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")
        PARTIAL = "partial", _("Completed with failures")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(User, on_delete=models.CASCADE, related_name="admin_operations")
    kind = models.CharField(max_length=32, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    academic_year_level = models.ForeignKey(
        AcademicYearLevel, on_delete=models.PROTECT, null=True, blank=True,
        related_name="admin_operations",
    )
    course_offering = models.ForeignKey(
        CourseOffering, on_delete=models.PROTECT, null=True, blank=True,
        related_name="admin_operations",
    )
    language = models.CharField(max_length=8, default="ar")
    # Frozen normalized input/selection and bounded execution cursor.
    input = models.JSONField(default=dict, blank=True)
    cursor = models.JSONField(default=dict, blank=True)
    conflict_key = models.CharField(max_length=120, blank=True)
    total = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    succeeded = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    lease_token = models.UUIDField(null=True, blank=True, editable=False)
    lease_until = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    result = models.JSONField(default=dict, blank=True)
    artifact_key = models.CharField(max_length=1024, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["kind", "status"], name="admin_op_kind_status_idx"),
            models.Index(fields=["actor", "-created_at"], name="admin_op_actor_created_idx"),
            models.Index(fields=["status", "lease_until"], name="admin_op_recovery_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "kind", "conflict_key"],
                condition=(
                    models.Q(status__in=["queued", "running", "waiting"])
                    & ~models.Q(conflict_key="")
                ),
                name="admin_operation_one_active_conflict",
            )
        ]

    def __str__(self):
        return f"{self.kind} ({self.status}) {self.pk}"


class DirectUploadAuthorization(models.Model):
    """One short-lived, exact-key capability for a browser-to-R2 file transfer.

    The browser sends the bytes straight to a private staging key; Django only
    authorizes before the transfer and validates the resulting object on
    finalize. A token or storage key is never authorization: every read
    rechecks the actor, purpose, target and status.
    """

    class Purpose(models.TextChoices):
        APK = "apk", _("App package")
        APPLICATION_DOCUMENT = "application_document", _("Application document")
        SUPPORT_ATTACHMENT = "support_attachment", _("Support attachment")
        TELEGRAM_ATTACHMENT = "telegram_attachment", _("Telegram attachment")
        HISTORICAL_INTAKE = "historical_intake", _("Historical intake file")
        LEGACY_USER_CSV = "legacy_user_csv", _("Legacy user CSV")
        QUIZ_JSON = "quiz_json", _("Quiz JSON")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending upload")
        FINALIZED = "finalized", _("Finalized")
        FAILED = "failed", _("Failed")
        EXPIRED = "expired", _("Expired")

    token = models.CharField(max_length=64, unique=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="direct_uploads",
    )
    # Server-generated target descriptor, for example "user:12" or
    # "applicant:<signed intent>". Never taken verbatim from the browser.
    target = models.CharField(max_length=200)
    purpose = models.CharField(max_length=32, choices=Purpose.choices)
    staging_key = models.CharField(max_length=500, unique=True)
    final_key = models.CharField(max_length=500, blank=True, default="")
    declared_filename = models.CharField(max_length=255)
    declared_content_type = models.CharField(max_length=120)
    declared_size = models.PositiveBigIntegerField()
    max_bytes = models.PositiveBigIntegerField()
    # Exact provider bucket chosen server-side for this purpose. Blank means the
    # default media bucket; support attachments may use their own bucket.
    bucket = models.CharField(max_length=120, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    finalized_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(
                fields=["status", "expires_at"], name="direct_upload_expiry_idx"
            ),
            models.Index(
                fields=["actor", "purpose", "status"], name="direct_upload_actor_idx"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(max_bytes__gt=0),
                name="direct_upload_max_bytes_positive",
            ),
            models.CheckConstraint(
                condition=Q(declared_size__gte=0),
                name="direct_upload_declared_size_nonneg",
            ),
        ]
        verbose_name = _("Direct Upload Authorization")
        verbose_name_plural = _("Direct Upload Authorizations")

    def __str__(self):
        return f"{self.purpose} ({self.status}) {self.pk}"


class LoginRateWindow(models.Model):
    """Database fallback for login throttling when Redis is unavailable.

    The Redis counters are the hot path. This table is written only during a
    cache outage so normal logins keep their cost and their limits.
    """

    class Scope(models.TextChoices):
        IP = "ip", _("IP address")
        USERNAME = "username", _("Username")

    scope = models.CharField(max_length=20, choices=Scope.choices)
    key = models.CharField(max_length=64)
    window_start = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = (("scope", "key", "window_start"),)
        indexes = [
            models.Index(fields=["window_start"], name="login_rate_window_idx"),
        ]
        verbose_name = _("Login rate window")
        verbose_name_plural = _("Login rate windows")

    def __str__(self):
        return f"{self.scope}:{self.count}@{self.window_start:%Y-%m-%d %H:%M}"


# Maximum duration accepted for a live capture timeline and its evidence.
MAX_COMPLETION_DURATION_MS = 24 * 60 * 60 * 1000


class LiveLectureSchedule(models.Model):
    """Bind an existing scheduled offering meeting to its capture room/source."""

    meeting = models.OneToOneField(
        AcademicYearLevelMeeting,
        on_delete=models.PROTECT,
        related_name="live_schedule",
    )
    # Materialized for database-enforced room/channel uniqueness across all
    # academic scopes on the same scheduled date.
    meeting_date = models.DateField(editable=False)
    room = models.PositiveSmallIntegerField()
    channel = models.PositiveSmallIntegerField()
    # Processing is enabled only for an explicit lesson in this meeting's
    # offering. Empty values keep capture available while the course team
    # completes the mapping; they never guess a lesson from its title.
    lesson = models.ForeignKey(
        "Lesson",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="live_lecture_schedules",
    )
    intended_parts = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["meeting_date", "room"]
        constraints = [
            models.UniqueConstraint(fields=["meeting_date", "room"], name="live_schedule_date_room_uniq"),
            models.UniqueConstraint(fields=["meeting_date", "channel"], name="live_schedule_date_channel_uniq"),
            models.CheckConstraint(condition=Q(room__gt=0), name="live_schedule_room_positive"),
            models.CheckConstraint(condition=Q(channel__gt=0), name="live_schedule_channel_positive"),
        ]
        verbose_name = _("Live Lecture Schedule")
        verbose_name_plural = _("Live Lecture Schedules")

    def __str__(self):
        return f"{self.meeting_date} - room {self.room} / channel {self.channel}"

    def clean(self):
        super().clean()
        if not self.meeting_id:
            return
        if self.meeting_date and self.meeting_date != self.meeting.meeting_date:
            raise ValidationError({"meeting": _("The live schedule date must match the academic meeting date.")})
        if self.pk:
            other_schedules = LiveLectureSchedule.objects.filter(meeting_date=self.meeting.meeting_date).exclude(pk=self.pk)
            if other_schedules.filter(room=self.room).exists():
                raise ValidationError({"room": _("A live schedule already uses this room on the meeting date.")})
            if other_schedules.filter(channel=self.channel).exists():
                raise ValidationError({"channel": _("A live schedule already uses this camera channel on the meeting date.")})
        if self.lesson_id and self.lesson.course_offering_id != self.meeting.course_offering_id:
            raise ValidationError({"lesson": _("The mapped lesson must belong to the scheduled meeting's offering.")})
        if not isinstance(self.intended_parts, list) or len(self.intended_parts) > 2:
            raise ValidationError({"intended_parts": _("Choose one or two intended lesson parts.")})
        if self.intended_parts:
            if self.lesson_id is None or len(self.intended_parts) not in {1, 2}:
                raise ValidationError({"intended_parts": _("Map a lesson before choosing one or two parts.")})
            if any(
                not isinstance(value, str)
                or not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", value)
                or value.startswith("automation-")
                for value in self.intended_parts
            ) or len(set(self.intended_parts)) != len(self.intended_parts):
                raise ValidationError({"intended_parts": _("Part IDs must be unique safe identifiers outside the automation namespace.")})
        if self.lesson_id and self.lesson.status != PublicationStatus.DRAFT:
            raise ValidationError({"lesson": _("Live processing requires a draft lesson.")})
        if self.lesson_id and not LiveLectureSession.objects.filter(schedule=self).exists():
            try:
                links = json.loads(self.lesson.links or "[]")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValidationError({"lesson": _("The mapped lesson has invalid media links.")}) from exc
            if links:
                raise ValidationError({"lesson": _("Choose an empty draft lesson for live processing.")})

    def save(self, *args, **kwargs):
        if self.meeting_id:
            self.meeting_date = self.meeting.meeting_date
        self.full_clean()
        return super().save(*args, **kwargs)


class LiveLectureSession(models.Model):
    """Durable identity and terminal state for one scheduled room capture."""

    class CaptureState(models.TextChoices):
        RECORDING = "recording", _("Recording")
        STOPPED = "stopped", _("Stopped")

    class LiveState(models.TextChoices):
        ACTIVE = "active", _("Active")
        ENDED = "ended", _("Ended")

    class ProcessingState(models.TextChoices):
        NOT_READY = "not_ready", _("Not ready")
        READY = "ready_for_processing", _("Ready for processing")
        REVIEW = "review_required", _("Review required")

    session_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording_session_id = models.CharField(max_length=128, unique=True)
    capture_run_id = models.CharField(max_length=128)
    schedule = models.OneToOneField(
        LiveLectureSchedule,
        on_delete=models.PROTECT,
        related_name="live_session",
    )
    request_metadata = models.JSONField(default=dict)
    # Inclusive sequence ranges, merged under the session row lock with each
    # durable receipt so status polling never has to load every fragment row.
    committed_ranges = models.JSONField(default=list, blank=True)
    scheduled_start_utc = models.DateTimeField()
    effective_stop_utc = models.DateTimeField()
    capture_anchor_utc = models.DateTimeField()
    accepted_deadline_version = models.PositiveSmallIntegerField(default=1)
    capture_state = models.CharField(
        max_length=16,
        choices=CaptureState.choices,
        default=CaptureState.RECORDING,
    )
    live_state = models.CharField(
        max_length=12,
        choices=LiveState.choices,
        default=LiveState.ACTIVE,
    )
    processing_state = models.CharField(
        max_length=24,
        choices=ProcessingState.choices,
        default=ProcessingState.NOT_READY,
    )
    actual_stop_utc = models.DateTimeField(null=True, blank=True)
    actual_elapsed_ms = models.PositiveBigIntegerField(null=True, blank=True)
    stop_metadata = models.JSONField(default=dict, blank=True)
    complete_revision = models.PositiveSmallIntegerField(default=0)
    complete_manifest = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "session_id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(effective_stop_utc__gt=F("scheduled_start_utc")),
                name="live_session_deadline_after_start",
            ),
            models.CheckConstraint(
                condition=Q(capture_anchor_utc__lte=F("scheduled_start_utc")),
                name="live_session_anchor_before_start",
            ),
            models.CheckConstraint(
                condition=(
                    Q(capture_state="recording", live_state="active", actual_stop_utc__isnull=True)
                    | Q(capture_state="stopped", live_state="ended", actual_stop_utc__isnull=False)
                ),
                name="live_session_stop_state_consistent",
            ),
        ]
        verbose_name = _("Live Lecture Session")
        verbose_name_plural = _("Live Lecture Sessions")

    def __str__(self):
        return f"{self.recording_session_id} ({self.live_state})"


class LiveLectureFragment(models.Model):
    """One immutable, checksummed fragment accepted from the recorder."""

    session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="fragments",
    )
    sequence = models.PositiveIntegerField()
    generation = models.PositiveIntegerField()
    start_ms = models.PositiveBigIntegerField()
    end_ms = models.PositiveBigIntegerField()
    duration_ms = models.PositiveIntegerField()
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    video_origin = models.CharField(max_length=16)
    audio_origin = models.CharField(max_length=16)
    discontinuity = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sequence"]
        constraints = [
            models.UniqueConstraint(fields=["session", "sequence"], name="live_fragment_session_sequence_uniq"),
            models.CheckConstraint(condition=Q(sequence__lt=6000), name="live_fragment_sequence_limit"),
            models.CheckConstraint(condition=Q(duration_ms__gte=1, duration_ms__lte=15000), name="live_fragment_duration_range"),
            models.CheckConstraint(condition=Q(size_bytes__gt=0), name="live_fragment_size_positive"),
            models.CheckConstraint(
                condition=Q(end_ms=F("start_ms") + F("duration_ms")),
                name="live_fragment_interval_matches_duration",
            ),
        ]
        indexes = [models.Index(fields=["session", "start_ms"], name="live_fragment_time_idx")]
        verbose_name = _("Live Lecture Fragment")
        verbose_name_plural = _("Live Lecture Fragments")

    def __str__(self):
        return f"{self.session_id} sequence {self.sequence}"

    def clean(self):
        super().clean()
        if self.duration_ms and self.end_ms != self.start_ms + self.duration_ms:
            raise ValidationError({"end_ms": _("The fragment end must match its start and duration.")})


class LiveLectureSourceRequest(models.Model):
    """One bounded recorder-pulled request and its durable response receipt."""

    class SourceKind(models.TextChoices):
        ORIGINAL_FRAGMENT = "original_fragment", _("Original fragment")
        MUXED_REPAIR = "muxed_repair", _("Muxed repair")

    class State(models.TextChoices):
        PENDING = "pending", _("Pending")
        RECEIVED = "received", _("Received")
        UNAVAILABLE = "unavailable", _("Unavailable")

    session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="source_requests",
    )
    revision = models.PositiveIntegerField()
    request_id = models.CharField(max_length=100)
    source_kind = models.CharField(max_length=24, choices=SourceKind.choices)
    sequence = models.PositiveSmallIntegerField(null=True, blank=True)
    start_ms = models.PositiveBigIntegerField(null=True, blank=True)
    end_ms = models.PositiveBigIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=24)
    max_size_bytes = models.PositiveIntegerField(default=8 * 1024 * 1024)
    expected_sha256 = models.CharField(max_length=64, null=True, blank=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    received_sha256 = models.CharField(max_length=64, blank=True, default="")
    received_size_bytes = models.PositiveIntegerField(null=True, blank=True)
    received_metadata = models.JSONField(default=dict, blank=True)
    unavailable_reason = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["session", "revision", "request_id"], name="live_request_identity_uniq"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="live_request_revision_positive"),
            models.CheckConstraint(condition=Q(max_size_bytes__gt=0, max_size_bytes__lte=8 * 1024 * 1024), name="live_request_size_bound"),
            models.CheckConstraint(
                condition=(
                    Q(source_kind="original_fragment", sequence__isnull=False, start_ms__isnull=True, end_ms__isnull=True)
                    | Q(source_kind="muxed_repair", sequence__isnull=True, start_ms__isnull=False, end_ms__isnull=False)
                ),
                name="live_request_source_shape",
            ),
            models.CheckConstraint(
                condition=(
                    Q(source_kind="original_fragment", sequence__lt=6000)
                    | Q(source_kind="muxed_repair", end_ms__gt=F("start_ms"))
                ),
                name="live_request_interval_valid",
            ),
        ]
        indexes = [models.Index(fields=["session", "revision", "state", "created_at"], name="live_request_pending_idx")]

    def __str__(self):
        return f"{self.session_id} {self.request_id} ({self.state})"


class LiveLectureProcessingJob(models.Model):
    """Idempotent V2 processing/review state for one session revision."""

    class State(models.TextChoices):
        WAITING_FOR_SOURCES = "waiting_for_sources", _("Waiting for sources")
        QUEUED = "queued", _("Queued")
        PROCESSING = "processing", _("Processing")
        REVIEW_REQUIRED = "review_required", _("Review required")
        FAILED = "failed", _("Failed")
        PUBLISHED = "published", _("Published")

    job_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="processing_jobs",
    )
    revision = models.PositiveIntegerField()
    lesson = models.ForeignKey("Lesson", on_delete=models.PROTECT, null=True, blank=True)
    part_ids = models.JSONField(default=list, blank=True)
    source_path = models.CharField(max_length=1024, blank=True, default="")
    source_size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    source_sha256 = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=24, choices=State.choices, default=State.WAITING_FOR_SOURCES)
    stage = models.CharField(max_length=64, blank=True, default="")
    progress_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    timing_version = models.CharField(max_length=64, blank=True, default="")
    timing_source_sha256 = models.CharField(max_length=64, blank=True, default="")
    timing_report = models.JSONField(default=dict, blank=True)
    approved_keep_ranges_ms = models.JSONField(default=list, blank=True)
    # Review evidence is persisted with the job so an operator can act on
    # exact missing-audio/black/silence intervals without reloading fragments.
    review_evidence = models.JSONField(default=dict, blank=True)
    r2_verified_receipt = models.JSONField(null=True, blank=True)
    academic_backup_receipt = models.JSONField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_live_processing_jobs",
    )
    owner_id = models.CharField(max_length=128, blank=True, default="")
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    backup_dispatched_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=80, blank=True, default="")
    publication_receipt = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["session", "revision"], name="live_processing_revision_uniq"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="live_processing_revision_positive"),
            models.CheckConstraint(
                condition=Q(progress_percent__isnull=True) | Q(progress_percent__lte=100),
                name="live_processing_progress_bound",
            ),
        ]
        indexes = [models.Index(fields=["state", "updated_at"], name="live_processing_state_idx")]

    def __str__(self):
        return f"{self.session_id} revision {self.revision} ({self.state})"


class LiveViewingSession(models.Model):
    """Short-lived, replaceable student authorization for one live lecture."""

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="live_viewing_sessions")
    lecture_session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="viewing_sessions",
    )
    session_id = models.CharField(max_length=64, unique=True)
    token_hash = models.CharField(max_length=64)
    heartbeat_sequence = models.PositiveIntegerField(default=0)
    last_payload_digest = models.CharField(max_length=64, blank=True, default="")
    last_acknowledgement = models.JSONField(default=dict, blank=True)
    last_heartbeat = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["student"],
                condition=Q(ended_at__isnull=True),
                name="live_view_one_open_per_student",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__gt=F("created_at")),
                name="live_view_expiry_after_create",
            ),
        ]
        indexes = [
            models.Index(fields=["lecture_session", "ended_at", "expires_at"], name="live_view_lease_idx"),
            models.Index(fields=["student", "last_heartbeat"], name="live_view_student_beat_idx"),
        ]
        verbose_name = _("Live Viewing Session")
        verbose_name_plural = _("Live Viewing Sessions")

    def __str__(self):
        return f"{self.student.username} viewing {self.lecture_session_id}"


class LiveLectureAttendanceEvidence(models.Model):
    """Unique live content intervals and final attendance outcome for one student."""

    class Status(models.TextChoices):
        PENDING_THRESHOLD = "pending_threshold", _("Pending live attendance threshold")
        PENDING_REVIEW = "pending_review", _("Pending operator review")
        AWARDED = "awarded", _("Awarded")
        NOT_AWARDED = "not_awarded", _("Not awarded")

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="live_attendance_evidence")
    lecture_session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="attendance_evidence",
    )
    watched_ranges_ms = models.JSONField(default=list, blank=True)
    unique_watched_ms = models.PositiveBigIntegerField(default=0)
    last_position_ms = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING_THRESHOLD)
    eligible_duration_ms = models.PositiveBigIntegerField(
        verbose_name=_("Eligible duration (ms)"),
        null=True,
        blank=True,
    )
    eligible_watched_ms = models.PositiveBigIntegerField(
        verbose_name=_("Eligible watched (ms)"),
        null=True,
        blank=True,
    )
    attendance_percent = models.DecimalField(
        verbose_name=_("Attendance percent"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )
    threshold_percent = models.DecimalField(
        verbose_name=_("Threshold percent"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )
    awarded_at = models.DateTimeField(verbose_name=_("Awarded at"), null=True, blank=True)
    evaluated_at = models.DateTimeField(verbose_name=_("Evaluated at"), null=True, blank=True)
    outcome_reason = models.CharField(
        verbose_name=_("Outcome reason"),
        max_length=96,
        blank=True,
        default="",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["lecture_session_id", "student_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "lecture_session"],
                name="live_attendance_student_session_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["lecture_session", "status"], name="live_attendance_status_idx"),
            models.Index(fields=["student", "updated_at"], name="live_attendance_student_idx"),
        ]
        verbose_name = _("Live Lecture Attendance Evidence")
        verbose_name_plural = _("Live Lecture Attendance Evidence")

    def __str__(self):
        return f"{self.student.username} - {self.lecture_session_id}: {self.unique_watched_ms} ms"


class LiveLecturePlatformOutage(models.Model):
    """One explicitly confirmed platform outage interval for a live session."""

    class Source(models.TextChoices):
        ADMIN = "admin", _("Admin confirmation")

    session = models.ForeignKey(
        LiveLectureSession,
        on_delete=models.PROTECT,
        related_name="platform_outages",
        verbose_name=_("Live lecture session"),
    )
    start_ms = models.PositiveBigIntegerField(verbose_name=_("Start (ms)"))
    end_ms = models.PositiveBigIntegerField(verbose_name=_("End (ms)"))
    source = models.CharField(
        verbose_name=_("Source"),
        max_length=32,
        choices=Source.choices,
        default=Source.ADMIN,
    )
    note = models.CharField(
        verbose_name=_("Note"),
        max_length=500,
        blank=True,
        default="",
    )
    confirmed_at = models.DateTimeField(verbose_name=_("Confirmed at"), default=timezone.now)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="confirmed_live_platform_outages",
        verbose_name=_("Confirmed by"),
    )

    class Meta:
        ordering = ["session_id", "start_ms", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(start_ms__gte=0),
                name="live_platform_outage_start_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(end_ms__gt=F("start_ms")),
                name="live_platform_outage_interval_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(end_ms__lte=MAX_COMPLETION_DURATION_MS),
                name="live_platform_outage_end_within_limit",
            ),
        ]
        indexes = [
            models.Index(fields=["session", "start_ms"], name="live_platform_outage_s_idx"),
        ]
        verbose_name = _("Live Lecture Platform Outage")
        verbose_name_plural = _("Live Lecture Platform Outages")

    def __str__(self):
        return f"{self.session_id}: {self.start_ms}-{self.end_ms} ms"

    def clean(self):
        super().clean()
        errors = {}
        if self.start_ms is not None and self.start_ms < 0:
            errors["start_ms"] = _("The outage start cannot be negative.")
        if (
            self.start_ms is not None
            and self.end_ms is not None
            and self.end_ms <= self.start_ms
        ):
            errors["end_ms"] = _("The outage end must be after its start.")
        if self.end_ms is not None and self.end_ms > MAX_COMPLETION_DURATION_MS:
            errors["end_ms"] = _("The outage end exceeds the maximum capture duration.")
        if errors:
            raise ValidationError(errors)
