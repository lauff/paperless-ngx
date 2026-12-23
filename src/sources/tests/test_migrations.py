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
