"""Folders that accepted uploads so far keep accepting them (#187)."""

from django.db import migrations


def set_modes(apps, schema_editor) -> None:
    from sources import legacy

    if legacy.uploads_were_enabled():
        apps.get_model("sources", "SourceDrive").objects.filter(
            agent_share__uploads_allowed=True,
        ).update(mode="upload_only")


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0012_modes_and_storage_locations"),
        ("sources_windows_agent", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(set_modes, migrations.RunPython.noop, elidable=True),
    ]
