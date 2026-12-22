from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("management_system", "0149_live_processing_output_receipt"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="livelecturefragment",
            name="live_fragment_duration_range",
        ),
        migrations.AddConstraint(
            model_name="livelecturefragment",
            constraint=models.CheckConstraint(
                condition=models.Q(("duration_ms__gte", 1), ("duration_ms__lte", 15000)),
                name="live_fragment_duration_range",
            ),
        ),
    ]
