from django.db import migrations
from django.db.models import F, Value
from django.db.models.functions import Concat


def fill_blank_level_names(apps, schema_editor):
    """Materialize the label the UI already shows for unnamed levels.

    The original legacy backfill created rows with ``("", "")`` names, which
    renders as "Level N" everywhere. Writing that canonical label into the row
    removes the silent empty value without guessing a real level title.
    """

    Level = apps.get_model("management_system", "Level")
    Level.objects.filter(name_en="").update(
        name_en=Concat(Value("Level "), F("ordering"))
    )
    Level.objects.filter(name_ar="").update(
        name_ar=Concat(Value("المستوى "), F("ordering"))
    )


class Migration(migrations.Migration):
    dependencies = [
        ("management_system", "0140_backfill_notification_group_key"),
    ]

    operations = [
        migrations.RunPython(fill_blank_level_names, migrations.RunPython.noop),
    ]
