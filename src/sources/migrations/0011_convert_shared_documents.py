"""Data for "one file, one document" (#188).

Existing documents with several files are split in the background after the
update (``sources.splitting``), not here: copying files takes too long.
"""

from django.db import migrations

ALL_DRIVES, ANY_DRIVE = 1000, 1001


def convert(apps, schema_editor) -> None:
    # A changed copy is a new version of its own document now.
    apps.get_model("sources", "PendingItem").objects.filter(kind="split").update(
        kind="modified",
    )
    # A document has only one file: "in all of these sources" finds nothing.
    apps.get_model("documents", "SavedViewFilterRule").objects.filter(
        rule_type=ALL_DRIVES,
    ).update(rule_type=ANY_DRIVE)


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0010_one_file_one_document"),
    ]

    operations = [
        migrations.RunPython(convert, migrations.RunPython.noop, elidable=True),
    ]
