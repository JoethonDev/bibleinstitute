from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("management_system", "0147_live_lecture_processing_bridge"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="mediaprocessingjob",
            name="live_part_end_ms",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mediaprocessingjob",
            name="live_part_start_ms",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mediaprocessingjob",
            name="live_processing_job",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="media_jobs", to="management_system.livelectureprocessingjob"),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="approved_keep_ranges_ms",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="reviewed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="reviewed_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="reviewed_live_processing_jobs", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="source_path",
            field=models.CharField(blank=True, default="", max_length=1024),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="source_size_bytes",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="source_sha256",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddConstraint(
            model_name="mediaprocessingjob",
            constraint=models.UniqueConstraint(condition=models.Q(("live_processing_job__isnull", False)), fields=("live_processing_job", "part_id"), name="live_media_job_part_uniq"),
        ),
        migrations.AddConstraint(
            model_name="mediaprocessingjob",
            constraint=models.CheckConstraint(condition=models.Q(("live_part_start_ms__isnull", True), ("live_part_end_ms__isnull", True)) | models.Q(("live_part_start_ms__isnull", False), ("live_part_end_ms__gt", models.F("live_part_start_ms"))), name="live_media_job_interval_valid"),
        ),
        migrations.AddConstraint(
            model_name="livelecturesourcerequest",
            constraint=models.CheckConstraint(condition=models.Q(("source_kind", "original_fragment"), ("sequence__lt", 6000)) | models.Q(("source_kind", "muxed_repair"), ("end_ms__gt", models.F("start_ms"))), name="live_request_interval_valid"),
        ),
    ]
