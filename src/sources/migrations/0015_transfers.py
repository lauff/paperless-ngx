"""Moves between sources and into paperless' own storage (#193)."""

import django.db.models.deletion
from django.db import migrations
from django.db import models

BATCH = 1000


def keep_in_place(apps, schema_editor) -> None:
    """Documents that paperless stores, with a storage path of a source, stay
    until their target changes ("?" is ``sources.fileops.UNKNOWN``)."""
    documents = apps.get_model("documents", "Document")._base_manager
    operations = apps.get_model("sources", "FileOperation")._base_manager
    targets = apps.get_model("sources", "StoragePathTarget")._base_manager
    ids = (
        documents.filter(
            storage_path__in=targets.filter(location="source").values("storage_path"),
            root_document__isnull=True,
            filename__isnull=False,
        )
        .exclude(filename="")
        .exclude(pk__in=operations.values("document"))
        .values_list("pk", flat=True)
    )
    ids = list(ids)
    for start in range(0, len(ids), BATCH):
        operations.bulk_create(
            operations.model(
                document_id=pk,
                kind="upload",
                status="idle",
                base_path="?",
                base_name="",
            )
            for pk in ids[start : start + BATCH]
        )


def restore(apps, schema_editor) -> None:
    operations = apps.get_model("sources", "FileOperation")._base_manager
    operations.filter(base_path="?").delete()
    operations.filter(kind="transfer").update(kind="move")
    operations.filter(kind="store").update(kind="upload")


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0014_file_operations"),
    ]

    operations = [
        migrations.AddField(
            model_name="fileoperation",
            name="old_drive",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="sources.sourcedrive",
                verbose_name="old drive",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="old_file",
            field=models.JSONField(
                blank=True,
                null=True,
                verbose_name="file to remove",
            ),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="kind",
            field=models.CharField(
                choices=[
                    ("upload", "Upload"),
                    ("move", "Move or rename"),
                    ("transfer", "Move to another source"),
                    ("store", "Move into Paperless"),
                ],
                default="move",
                max_length=16,
                verbose_name="kind",
            ),
        ),
        migrations.RunPython(keep_in_place, restore),
    ]
