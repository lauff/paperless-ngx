"""Make existing source names unique before the API starts enforcing it (#146)."""

from django.db import migrations


def deduplicate(apps, schema_editor):
    from sources.naming import deduplicate_names

    deduplicate_names(apps.get_model("sources", "SourceDrive"))


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0005_pending_items"),
    ]

    operations = [
        migrations.RunPython(deduplicate, migrations.RunPython.noop),
    ]
