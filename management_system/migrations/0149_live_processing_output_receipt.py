from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("management_system", "0148_live_processing_worker_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="academic_backup_receipt",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="livelectureprocessingjob",
            name="r2_verified_receipt",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
