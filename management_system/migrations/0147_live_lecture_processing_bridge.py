import uuid

from django.db import migrations, models
import django.db.models.deletion
from django.utils.translation import gettext_lazy as _


class Migration(migrations.Migration):

    dependencies = [
        ("management_system", "0146_live_lecture_streaming_v2"),
    ]

    operations = [
        migrations.AddField(
            model_name="livelectureschedule",
            name="intended_parts",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="livelectureschedule",
            name="lesson",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="live_lecture_schedules", to="management_system.lesson"),
        ),
        migrations.CreateModel(
            name="LiveLectureSourceRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("revision", models.PositiveIntegerField()),
                ("request_id", models.CharField(max_length=100)),
                ("source_kind", models.CharField(choices=[("original_fragment", _("Original fragment")), ("muxed_repair", _("Muxed repair"))], max_length=24)),
                ("sequence", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("start_ms", models.PositiveBigIntegerField(blank=True, null=True)),
                ("end_ms", models.PositiveBigIntegerField(blank=True, null=True)),
                ("reason", models.CharField(max_length=24)),
                ("max_size_bytes", models.PositiveIntegerField(default=8388608)),
                ("expected_sha256", models.CharField(blank=True, max_length=64, null=True)),
                ("state", models.CharField(choices=[("pending", _("Pending")), ("received", _("Received")), ("unavailable", _("Unavailable"))], default="pending", max_length=16)),
                ("received_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("received_size_bytes", models.PositiveIntegerField(blank=True, null=True)),
                ("received_metadata", models.JSONField(blank=True, default=dict)),
                ("unavailable_reason", models.CharField(blank=True, default="", max_length=32)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("session", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="source_requests", to="management_system.livelecturesession")),
            ],
            options={
                "ordering": ["created_at", "pk"],
            },
        ),
        migrations.AddConstraint(
            model_name="livelecturesourcerequest",
            constraint=models.UniqueConstraint(fields=("session", "revision", "request_id"), name="live_request_identity_uniq"),
        ),
        migrations.AddConstraint(
            model_name="livelecturesourcerequest",
            constraint=models.CheckConstraint(condition=models.Q(("revision__gt", 0)), name="live_request_revision_positive"),
        ),
        migrations.AddConstraint(
            model_name="livelecturesourcerequest",
            constraint=models.CheckConstraint(condition=models.Q(("max_size_bytes__gt", 0), ("max_size_bytes__lte", 8388608)), name="live_request_size_bound"),
        ),
        migrations.AddConstraint(
            model_name="livelecturesourcerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_kind", "original_fragment"), ("sequence__isnull", False), ("start_ms__isnull", True), ("end_ms__isnull", True)) | models.Q(("source_kind", "muxed_repair"), ("sequence__isnull", True), ("start_ms__isnull", False), ("end_ms__isnull", False)),
                name="live_request_source_shape",
            ),
        ),
        migrations.AddIndex(
            model_name="livelecturesourcerequest",
            index=models.Index(fields=["session", "revision", "state", "created_at"], name="live_request_pending_idx"),
        ),
        migrations.CreateModel(
            name="LiveLectureProcessingJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("job_id", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("revision", models.PositiveIntegerField()),
                ("part_ids", models.JSONField(blank=True, default=list)),
                ("state", models.CharField(choices=[("waiting_for_sources", _("Waiting for sources")), ("queued", _("Queued")), ("processing", _("Processing")), ("review_required", _("Review required")), ("failed", _("Failed")), ("published", _("Published"))], default="waiting_for_sources", max_length=24)),
                ("stage", models.CharField(blank=True, default="", max_length=64)),
                ("progress_percent", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("timing_version", models.CharField(blank=True, default="", max_length=64)),
                ("timing_source_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("timing_report", models.JSONField(blank=True, default=dict)),
                ("error_code", models.CharField(blank=True, default="", max_length=80)),
                ("publication_receipt", models.JSONField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("lesson", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to="management_system.lesson")),
                ("session", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="processing_jobs", to="management_system.livelecturesession")),
            ],
            options={
                "ordering": ["-created_at", "pk"],
            },
        ),
        migrations.AddConstraint(
            model_name="livelectureprocessingjob",
            constraint=models.UniqueConstraint(fields=("session", "revision"), name="live_processing_revision_uniq"),
        ),
        migrations.AddConstraint(
            model_name="livelectureprocessingjob",
            constraint=models.CheckConstraint(condition=models.Q(("revision__gt", 0)), name="live_processing_revision_positive"),
        ),
        migrations.AddConstraint(
            model_name="livelectureprocessingjob",
            constraint=models.CheckConstraint(condition=models.Q(("progress_percent__isnull", True), ("progress_percent__lte", 100), _connector="OR"), name="live_processing_progress_bound"),
        ),
        migrations.AddIndex(
            model_name="livelectureprocessingjob",
            index=models.Index(fields=["state", "updated_at"], name="live_processing_state_idx"),
        ),
    ]
