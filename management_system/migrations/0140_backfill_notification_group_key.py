from django.db import migrations


def backfill_group_key(apps, schema_editor):
    """Hash every existing notification row with the canonical helper."""

    from management_system.models import student_notification_group_key

    StudentNotification = apps.get_model("management_system", "StudentNotification")
    batch = []
    queryset = StudentNotification.objects.order_by("pk").only(
        "pk",
        "notification_type",
        "entity_id",
        "offering_id",
        "announcement_id",
        "idempotency_key",
        "body_ar",
        "body_en",
        "title_ar",
        "title_en",
        "group_key",
    )
    for notification in queryset.iterator(chunk_size=1000):
        notification.group_key = student_notification_group_key(notification)
        batch.append(notification)
        if len(batch) >= 1000:
            StudentNotification.objects.bulk_update(batch, ["group_key"], batch_size=1000)
            batch = []
    if batch:
        StudentNotification.objects.bulk_update(batch, ["group_key"], batch_size=1000)


class Migration(migrations.Migration):
    # The backfill updates the whole notification table; one transaction would
    # hold it for the entire run. Each batch commits instead, and the schema
    # migration is separate so this step can be re-run safely.
    atomic = False

    dependencies = [
        ("management_system", "0139_notification_group_key"),
    ]

    operations = [
        migrations.RunPython(backfill_group_key, migrations.RunPython.noop),
    ]
