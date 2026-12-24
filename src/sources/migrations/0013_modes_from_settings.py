"""Modes and storage locations from the settings used so far (#187).

Moves no file: only the uploads that were already allowed stay allowed.
"""

from django.db import migrations


def set_modes(apps, schema_editor) -> None:
    from sources import legacy

    # Shared folders of Windows PCs: sources_windows_agent 0002.
    if legacy.onedrive_uploads_were_enabled():
        apps.get_model("sources", "SourceDrive").objects.filter(
            account__adapter_type="onedrive",
        ).update(mode="upload_only")


def convert_storage_paths(apps, schema_editor) -> None:
    """The short name at the start of a path becomes the storage location.

    Without uploads it never had a meaning and may just be a folder, so the
    path stays and an admin can convert it on the Sources page.
    """
    from sources import legacy
    from sources.storage_paths import split_short_name

    StoragePath = apps.get_model("documents", "StoragePath")
    Target = apps.get_model("sources", "StoragePathTarget")
    drives = {
        drive.short_name: drive
        for drive in apps.get_model("sources", "SourceDrive").objects.all()
    }
    convert = legacy.uploads_were_enabled()
    for storage_path in StoragePath.objects.order_by("pk"):
        split = split_short_name(storage_path.path)
        if split is None or split[0] not in drives:
            continue
        if not convert:
            Target.objects.create(storage_path=storage_path, review="candidate")
            continue
        short_name, path = split
        Target.objects.create(
            storage_path=storage_path,
            location="source",
            drive=drives[short_name],
            review="converted",
            original_path=storage_path.path,
        )
        storage_path.path = path
        storage_path.save(update_fields=["path"])


class Migration(migrations.Migration):
    dependencies = [
        ("sources", "0012_modes_and_storage_locations"),
    ]

    operations = [
        migrations.RunPython(set_modes, migrations.RunPython.noop, elidable=True),
        migrations.RunPython(
            convert_storage_paths,
            migrations.RunPython.noop,
            elidable=True,
        ),
    ]
