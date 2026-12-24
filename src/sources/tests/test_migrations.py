"""The sources migrations apply and reverse cleanly."""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
class TestMigrationReversible:
    def test_migrate_to_zero_and_back(self) -> None:
        tables_before = set(connection.introspection.table_names())
        assert "sources_documentlocation" in tables_before
        executor = MigrationExecutor(connection)
        executor.migrate([("sources", None)])
        tables = set(connection.introspection.table_names())
        assert not {t for t in tables if t.startswith("sources_")}
        assert "documents_document" in tables
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        # all leaves: adapter apps that depend on ``sources`` were unapplied too
        executor.migrate(executor.loader.graph.leaf_nodes())
        assert set(connection.introspection.table_names()) == tables_before


@pytest.mark.django_db(transaction=True)
def test_existing_accounts_must_be_confirmed() -> None:
    """Connected before #179: pass nothing on until somebody confirms it."""
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([("sources", "0008_backlog_worker")])
    try:
        apps = executor.loader.project_state([("sources", "0008_backlog_worker")]).apps
        old = apps.get_model("sources", "SourceAccount").objects.create(
            adapter_type="local",
            name="Old",
        )
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
    from sources.models import SourceAccount

    assert SourceAccount.objects.get(pk=old.pk).permissions_confirmed is False
    new = SourceAccount.objects.create(adapter_type="local", name="New")
    assert new.permissions_confirmed is True


@pytest.mark.django_db(transaction=True)
def test_shared_documents_are_converted() -> None:
    """Queued split-offs and saved views of the old concept (#188)."""
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [("sources", "0009_source_permissions")]
    executor.migrate(before)
    try:
        executor = MigrationExecutor(connection)
        apps = executor.loader.project_state(
            [*before, *(leaf for leaf in leaves if leaf[0] == "documents")],
        ).apps
        account = apps.get_model("sources", "SourceAccount").objects.create(
            adapter_type="local",
            name="Old",
        )
        drive = apps.get_model("sources", "SourceDrive").objects.create(
            account=account,
            external_id="/x",
            name="Old",
            short_name="old",
        )
        pending = apps.get_model("sources", "PendingItem")
        for kind in ("new", "modified", "split"):
            pending.objects.create(drive=drive, key=kind, path=kind, kind=kind)
        view = apps.get_model("documents", "SavedView").objects.create(name="View")
        rules = apps.get_model("documents", "SavedViewFilterRule")
        for rule_type in (1, 1000, 1002):
            rules.objects.create(saved_view=view, rule_type=rule_type, value="7")
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
    from documents.models import SavedViewFilterRule
    from sources.models import PendingItem

    assert dict(PendingItem.objects.values_list("key", "kind")) == {
        "new": "new",
        "modified": "modified",
        "split": "modified",
    }
    assert sorted(
        SavedViewFilterRule.objects.values_list("rule_type", "value"),
    ) == [(1, "7"), (1001, "7"), (1002, "7")]


@pytest.mark.django_db(transaction=True)
def test_outbox_becomes_the_queue_for_all_operations() -> None:
    """Waiting and interrupted uploads continue after the update (#191)."""
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [("sources", "0013_modes_from_settings")]
    states = ("waiting", "queued", "uploading", "done", "failed")
    executor.migrate(before)
    try:
        executor = MigrationExecutor(connection)
        apps = executor.loader.project_state(
            [*before, *(leaf for leaf in leaves if leaf[0] == "documents")],
        ).apps
        for state in states:
            document = apps.get_model("documents", "Document").objects.create(
                title=state,
                checksum=state,
                filename=f"{state}.pdf",
            )
            apps.get_model("sources", "OutboxItem").objects.create(
                document=document,
                status=state,
                folder="/F",
                file_name="a.pdf",
                external_id=state,
                attempts=2,
            )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        from sources.models import FileOperation

        rows = {row.document.title: row for row in FileOperation.objects.all()}
        assert {title: row.status for title, row in rows.items()} == {
            "waiting": "waiting",
            "queued": "queued",
            "uploading": "running",
            "done": "done",
            "failed": "failed",
        }
        assert {row.kind for row in rows.values()} == {"upload"}
        assert {row.base_path for row in rows.values()} == {None}
        assert rows["uploading"].external_id == "uploading"
        assert rows["failed"].attempts == 0

        # and back: only what the outbox knew
        FileOperation.objects.filter(status="failed").update(kind="move")
        FileOperation.objects.filter(status="queued").update(status="confirm")
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        outbox = apps.get_model("sources", "OutboxItem")._base_manager
        assert dict(outbox.values_list("external_id", "status")) == {
            "waiting": "waiting",
            "queued": "waiting",
            "uploading": "uploading",
            "done": "done",
        }
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)


@pytest.mark.django_db(transaction=True)
def test_stored_documents_of_a_source_stay_after_the_update() -> None:
    """A storage path with a source only counts once it changes (#193)."""
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [("sources", "0014_file_operations")]
    executor.migrate(before)
    try:
        executor = MigrationExecutor(connection)
        apps = executor.loader.project_state(
            [*before, *(leaf for leaf in leaves if leaf[0] == "documents")],
        ).apps
        paths = {}
        for location in ("source", "current"):
            paths[location] = apps.get_model("documents", "StoragePath").objects.create(
                name=location,
                path=location,
            )
            apps.get_model("sources", "StoragePathTarget").objects.create(
                storage_path=paths[location],
                location=location,
            )
        for title, location, filename in (
            ("stored", "source", "a.pdf"),
            ("known", "source", "b.pdf"),
            ("current", "current", "c.pdf"),
            ("indexed", "source", None),
        ):
            document = apps.get_model("documents", "Document").objects.create(
                title=title,
                checksum=title,
                filename=filename,
                storage_path=paths[location],
            )
            if title == "known":
                apps.get_model("sources", "FileOperation").objects.create(
                    document=document,
                    kind="upload",
                    base_path="x",
                )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        from sources import fileops
        from sources.models import FileOperation

        rows = FileOperation.objects.values_list(
            "document__title",
            "kind",
            "status",
            "base_path",
        )
        assert set(rows) == {
            ("stored", "upload", "idle", fileops.UNKNOWN),
            ("known", "upload", "idle", "x"),
        }

        # and back
        FileOperation.objects.filter(base_path="x").update(kind="transfer")
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        operation = apps.get_model("sources", "FileOperation")._base_manager.get()
        assert (operation.base_path, operation.kind) == ("x", "move")
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
