"""The outbox becomes the queue for all file operations (#191)."""

import django.db.models.deletion
from django.db import migrations
from django.db import models


def convert(apps, schema_editor) -> None:
    """The rows of the outbox are uploads, and "uploading" is "running" now.

    What was not uploaded yet is evaluated again by the next periodic run.
    """
    operations = apps.get_model("sources", "FileOperation")._base_manager
    operations.update(kind="upload")
    operations.filter(status="uploading").update(status="running")
    # Without attempts: failed because of the target, so it is looked at again.
    operations.filter(status="failed").update(attempts=0)


def restore(apps, schema_editor) -> None:
    operations = apps.get_model("sources", "FileOperation")._base_manager
    operations.filter(kind="move").exclude(status="done").delete()
    operations.filter(status="running").update(status="uploading")
    operations.filter(status__in=("idle", "collected", "confirm", "refused")).update(
        status="waiting",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0013_modes_from_settings"),
    ]

    operations = [
        migrations.RenameModel(old_name="OutboxItem", new_name="FileOperation"),
        migrations.RenameField(
            model_name="fileoperation",
            old_name="approved_at",
            new_name="queued_at",
        ),
        migrations.RenameField(
            model_name="fileoperation",
            old_name="uploaded_at",
            new_name="finished_at",
        ),
        migrations.AlterModelOptions(
            name="fileoperation",
            options={
                "ordering": ("created", "pk"),
                "verbose_name": "file operation",
                "verbose_name_plural": "file operations",
            },
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="base_name",
            field=models.TextField(
                blank=True,
                null=True,
                verbose_name="evaluated name",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="base_path",
            field=models.TextField(
                blank=True,
                null=True,
                verbose_name="evaluated path",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="cause",
            field=models.CharField(
                choices=[("change", "Change of a document"), ("indexing", "Indexing")],
                default="change",
                max_length=16,
                verbose_name="cause",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="collected_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="planned at",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="confirmed",
            field=models.BooleanField(default=False, verbose_name="confirmed"),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="indexing",
            field=models.BooleanField(default=False, verbose_name="being indexed"),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="kind",
            field=models.CharField(
                choices=[("upload", "Upload"), ("move", "Move or rename")],
                default="move",
                max_length=16,
                verbose_name="kind",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="merged_into",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                verbose_name="merged into",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="not_before",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="not before",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="old_path",
            field=models.TextField(blank=True, verbose_name="old path"),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="source_down",
            field=models.BooleanField(
                default=False,
                verbose_name="source not reachable",
            ),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="wanted_name",
            field=models.TextField(blank=True, verbose_name="wanted name"),
        ),
        migrations.AddField(
            model_name="fileoperation",
            name="wanted_path",
            field=models.TextField(blank=True, verbose_name="wanted path"),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="document",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="file_operation",
                to="documents.document",
                verbose_name="document",
            ),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="drive",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="file_operations",
                to="sources.sourcedrive",
                verbose_name="target drive",
            ),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="finished_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="finished"),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="path",
            field=models.TextField(blank=True, verbose_name="new path"),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="queued_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="queued at"),
        ),
        migrations.AlterField(
            model_name="fileoperation",
            name="status",
            field=models.CharField(
                choices=[
                    ("idle", "Nothing to do"),
                    ("waiting", "Waiting for the inbox tag"),
                    ("collected", "Planned"),
                    ("confirm", "Waiting for confirmation"),
                    ("queued", "Queued"),
                    ("running", "Running"),
                    ("done", "Done"),
                    ("failed", "Failed"),
                    ("refused", "Not allowed by the mode"),
                ],
                db_index=True,
                default="idle",
                max_length=16,
                verbose_name="status",
            ),
        ),
        migrations.AddIndex(
            model_name="fileoperation",
            index=models.Index(fields=["drive", "status"], name="sources_fileop_drive"),
        ),
        migrations.RunPython(convert, restore),
    ]
