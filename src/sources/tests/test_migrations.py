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
