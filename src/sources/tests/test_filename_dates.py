"""Creation date from file names that start with YYYYMMDD (#212)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from auditlog.registry import auditlog
from django.contrib.auth.models import Permission
from django.utils import timezone
from guardian.shortcuts import assign_perm
from rest_framework.test import APIClient

from documents.models import Document
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.tasks import bulk_update_documents
from paperless_testing.factories import DocumentFactory
from sources import filename_dates
from sources import sorting
from sources.models import SourceDrive

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from sources.testing.cloud import Cloud

DATES = "/api/sources/filename-dates/"
PREVIEW = f"{DATES}preview/"
OLD = datetime.date(2020, 1, 1)
NEW = datetime.date(2024, 12, 26)


def client_of(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def client(admin_user) -> APIClient:
    return client_of(admin_user)


@pytest.fixture
def history() -> None:
    """Tests of the importer switch the audit log off for their whole process."""
    if not auditlog.contains(Document):
        auditlog.register(
            Document,
            m2m_fields={"tags"},
            exclude_fields=["content_length", "modified"],
        )


@pytest.fixture
def updates(monkeypatch: pytest.MonkeyPatch) -> list[list[int]]:
    """Run the task for changed documents right away and record it."""
    calls: list[list[int]] = []

    def run(*, kwargs, headers) -> None:
        calls.append(kwargs["document_ids"])
        bulk_update_documents(**kwargs)

    monkeypatch.setattr(bulk_update_documents, "apply_async", run)
    return calls


def preview(client: APIClient, *documents: Document) -> dict:
    response = client.post(
        PREVIEW,
        {"documents": [d.pk for d in documents]},
        format="json",
    )
    assert response.status_code == 200, response.data
    return response.data


def start(cloud: Cloud, client: APIClient, *documents: Document, **data) -> int:
    with cloud.capture(execute=True):
        response = client.post(
            DATES,
            {"documents": [d.pk for d in documents], **data},
            format="json",
        )
    assert response.status_code == 200, response.data
    return response.data["count"]


def created(document: Document) -> datetime.date:
    return Document.objects.get(pk=document.pk).created


class TestParse:
    @pytest.mark.parametrize(
        "name",
        [
            "20241226_Rechnung.pdf",
            "20241226 Rechnung.pdf",
            "20241226-Rechnung.pdf",
            "20241226Rechnung.pdf",
            "20241226.pdf",
        ],
    )
    def test_date(self, name: str) -> None:
        assert filename_dates.parse(name) == NEW

    @pytest.mark.parametrize(
        "name",
        [
            None,
            "",
            "Rechnung.pdf",
            "Rechnung_20241226.pdf",
            " 20241226.pdf",
            "20241399_Rechnung.pdf",
            "20230229_Rechnung.pdf",
            "00000000.pdf",
            "19001231_x.pdf",
            "99991231_x.pdf",
            "2024122_x.pdf",
            "202412261_x.pdf",
            "20241226123456.pdf",
            "2024-12-26.pdf",
            "٢٠٢٤١٢٢٦.pdf",
        ],
    )
    def test_no_date(self, name: str | None) -> None:
        assert filename_dates.parse(name) is None

    def test_today_is_the_latest(self) -> None:
        today = timezone.localdate()
        assert filename_dates.parse(f"{today:%Y%m%d}.pdf") == today
        tomorrow = today + datetime.timedelta(days=1)
        assert filename_dates.parse(f"{tomorrow:%Y%m%d}.pdf") is None

    def test_ignored_dates(self, settings: SettingsWrapper) -> None:
        settings.IGNORE_DATES = {NEW}
        assert filename_dates.parse("20241226_x.pdf") is None

    def test_new_file(self, settings: SettingsWrapper) -> None:
        settings.TIME_ZONE = "America/New_York"
        date = filename_dates.date_of_new_file("20241226_x.pdf")
        assert date is not None
        assert timezone.is_aware(date)
        assert timezone.localtime(date).date() == date.date() == NEW
        settings.SOURCES_DATE_FROM_FILENAME = False
        assert filename_dates.date_of_new_file("20241226_x.pdf") is None


class TestPreview:
    def test_compares_with_the_file_names(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        wrong = cloud.indexed("/20241226_a.pdf", b"a", created=OLD, title="A")
        stored = DocumentFactory(
            filename="0001.pdf",
            original_filename="20241226_b.pdf",
            created=OLD,
        )
        right = cloud.indexed("/20241226_c.pdf", b"c", created=NEW)
        other = cloud.indexed("/d.pdf", b"d", created=OLD)
        plan = preview(client, wrong, stored, right, other)
        assert plan == {
            "changes": [
                {
                    "document": wrong.pk,
                    "title": "A",
                    "file_name": "20241226_a.pdf",
                    "old_date": "2020-01-01",
                    "new_date": "2024-12-26",
                    "changed_later": False,
                    "new_path": None,
                },
                {
                    "document": stored.pk,
                    "title": stored.title,
                    "file_name": "20241226_b.pdf",
                    "old_date": "2020-01-01",
                    "new_date": "2024-12-26",
                    "changed_later": False,
                    "new_path": None,
                },
            ],
            "not_permitted": 0,
            "correct": 1,
            "without_date": 1,
            "history_known": True,
            "starts_workflows": False,
            "limit": 50,
        }
        assert created(wrong) == OLD

    def test_uses_the_current_name_in_the_source(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        document = cloud.indexed(
            "/20241226_a.pdf",
            created=OLD,
            original_filename="20230101_a.pdf",
        )
        assert preview(client, document)["changes"][0]["new_date"] == "2024-12-26"

    def test_ignores_a_date_that_paperless_wrote(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        path = "{{ created_year }}{{ created_month }}{{ created_day }}_{{ title }}"
        document = cloud.indexed(
            "/20200101_Bill (PPL-1).pdf",
            created=OLD,
            title="Bill",
            original_filename="20241226_Bill.pdf",
            storage_path=cloud.storage_path(path, "current"),
        )
        (change,) = preview(client, document)["changes"]
        assert change["file_name"] == "20241226_Bill.pdf"
        assert change["new_date"] == "2024-12-26"
        assert change["new_path"] == "/business/20241226_Bill.pdf"

    def test_a_title_with_a_date_is_not_written_by_paperless(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        document = cloud.indexed(
            "/20241226_Bill.pdf",
            created=OLD,
            original_filename="20230101_Bill.pdf",
            storage_path=cloud.storage_path("{{ title }}", "current"),
        )
        (change,) = preview(client, document)["changes"]
        assert change["new_date"] == "2024-12-26"

    def test_workflows(self, cloud: Cloud, client: APIClient) -> None:
        trigger = WorkflowTrigger.objects.create(
            type=WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
        )
        workflow = Workflow.objects.create(name="w", order=0, enabled=True)
        workflow.triggers.add(trigger)
        workflow.actions.add(WorkflowAction.objects.create())
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        assert preview(client, document)["starts_workflows"] is True
        Workflow.objects.update(enabled=False)
        assert preview(client, document)["starts_workflows"] is False


@pytest.mark.usefixtures("history")
class TestStart:
    def test_sets_the_date(
        self,
        cloud: Cloud,
        client: APIClient,
        updates: list,
    ) -> None:
        first = cloud.indexed("/20241226_a.pdf", b"a", created=OLD)
        second = cloud.indexed("/b.pdf", b"b", created=OLD)
        assert start(cloud, client, first, second) == 1
        assert created(first) == NEW
        assert created(second) == OLD
        assert updates == [[first.pk]]
        assert start(cloud, client, first, second) == 0
        assert updates == [[first.pk]]

    def test_history(
        self,
        cloud: Cloud,
        client: APIClient,
        admin_user,
        updates: list,
    ) -> None:
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        start(cloud, client, document)
        response = client.get(f"/api/documents/{document.pk}/history/")
        entry = next(e for e in response.data if "created" in e["changes"])
        assert entry["changes"]["created"] == ["2020-01-01", "2024-12-26"]
        assert entry["actor"]["id"] == admin_user.pk

    def test_a_date_changed_later_stays(
        self,
        cloud: Cloud,
        client: APIClient,
        updates: list,
    ) -> None:
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        response = client.patch(
            f"/api/documents/{document.pk}/",
            {"created": "2021-05-05"},
            format="json",
        )
        assert response.status_code == 200
        assert preview(client, document)["changes"][0]["changed_later"] is True
        assert start(cloud, client, document) == 0
        assert start(cloud, client, document, include_changed=True) == 1
        assert created(document) == NEW
        # Its own correction does not count as a change by the user
        cloud.backend.move("/20241226_a.pdf", "/20241225_a.pdf")
        cloud.sync()
        assert preview(client, document)["changes"][0]["changed_later"] is False

    def test_other_changes_do_not_count(self, cloud: Cloud, client: APIClient) -> None:
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        client.patch(
            f"/api/documents/{document.pk}/",
            {"title": "New", "created": "2020-01-01"},
            format="json",
        )
        assert preview(client, document)["changes"][0]["changed_later"] is False

    def test_without_audit_log(
        self,
        cloud: Cloud,
        client: APIClient,
        monkeypatch: pytest.MonkeyPatch,
        updates: list,
    ) -> None:
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        # Not the setting: upstream reads it when its modules are imported
        monkeypatch.setattr(filename_dates, "history_known", lambda: False)
        assert preview(client, document)["history_known"] is False
        assert start(cloud, client, document) == 1

    def test_changed_since_the_plan(self, cloud: Cloud, updates: list) -> None:
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        plan = filename_dates.plan([document.pk], changeable=[document.pk])
        Document.objects.update(created=datetime.date(2021, 5, 5))
        assert filename_dates.start(plan.changes) == 0
        assert created(document) == datetime.date(2021, 5, 5)

    def test_without_sources(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
        updates: list,
    ) -> None:
        document = DocumentFactory(
            filename="1.pdf",
            original_filename="20241226_b.pdf",
            created=OLD,
        )
        settings.SOURCES_ENABLED = False
        assert start(cloud, client, document) == 1


class TestFiles:
    PATH = "{{ created_year }}/{{ title }}"

    def test_moves_as_previewed(
        self,
        cloud: Cloud,
        client: APIClient,
        updates: list,
    ) -> None:
        document = cloud.indexed(
            "/2020/20241226_a.pdf",
            created=OLD,
            storage_path=cloud.storage_path(self.PATH),
        )
        (change,) = preview(client, document)["changes"]
        assert change["new_path"] == "/business/2024/20241226_a.pdf"
        assert cloud.paths == ["/2020/20241226_a.pdf"]
        start(cloud, client, document)
        cloud.work()
        assert cloud.paths == ["/2024/20241226_a.pdf"]

    def test_storage_path_without_the_date(
        self,
        cloud: Cloud,
        client: APIClient,
        updates: list,
    ) -> None:
        # Not at its storage path, but the date is no reason to move it now
        document = cloud.indexed(
            "/20241226_a.pdf",
            created=OLD,
            storage_path=cloud.storage_path("Bills/{{ title }}"),
        )
        assert preview(client, document)["changes"][0]["new_path"] is None
        start(cloud, client, document)
        cloud.work()
        assert cloud.paths == ["/20241226_a.pdf"]

    def test_read_only(self, cloud: Cloud, client: APIClient, updates: list) -> None:
        cloud.set_mode(SourceDrive.Mode.READ_ONLY)
        document = cloud.indexed(
            "/2020/20241226_a.pdf",
            created=OLD,
            storage_path=cloud.storage_path(self.PATH, "current"),
        )
        assert preview(client, document)["changes"][0]["new_path"] is None
        start(cloud, client, document)
        cloud.work()
        assert created(document) == NEW
        assert cloud.paths == ["/2020/20241226_a.pdf"]


class TestPermissions:
    @pytest.fixture
    def user(self, django_user_model):
        user = django_user_model.objects.create_user("plain")
        user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=["view_document", "change_document"],
            ),
        )
        return user

    def test_only_changeable_documents(
        self,
        cloud: Cloud,
        user,
        admin_user,
        updates: list,
    ) -> None:
        own, visible, hidden = (
            cloud.indexed(f"/20241226_{n}.pdf", n.encode(), created=OLD, owner=owner)
            for n, owner in (("a", user), ("b", admin_user), ("c", admin_user))
        )
        assign_perm("view_document", user, visible)
        client = client_of(user)
        plan = preview(client, own, visible)
        assert [c["document"] for c in plan["changes"]] == [own.pk]
        assert plan["not_permitted"] == 1
        response = client.post(DATES, {"documents": [hidden.pk]}, format="json")
        assert response.status_code in {200, 400, 403}
        assert start(cloud, client, own, visible) == 1
        assert [created(d) for d in (own, visible, hidden)] == [NEW, OLD, OLD]

    def test_needs_the_right_to_change_documents(
        self,
        cloud: Cloud,
        django_user_model,
    ) -> None:
        client = client_of(django_user_model.objects.create_user("nobody"))
        for url in (DATES, PREVIEW):
            assert client.post(url, {"documents": []}).status_code == 403

    def test_limit(
        self,
        cloud: Cloud,
        client: APIClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sorting, "MAX_DOCUMENTS", 1)
        documents = [cloud.indexed(f"/{n}.pdf", n.encode()) for n in "ab"]
        response = client.post(
            PREVIEW,
            {"documents": [d.pk for d in documents]},
            format="json",
        )
        assert response.status_code == 400


class TestSuggestions:
    @pytest.mark.parametrize("order", [None, "YMD"])
    def test_indexed_document(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
        order: str | None,
    ) -> None:
        settings.FILENAME_DATE_ORDER = order
        document = cloud.indexed("/20241226_a.pdf", created=OLD)
        Document.objects.update(content="Date: 03.04.2021")
        response = client.get(f"/api/documents/{document.pk}/suggestions/")
        assert response.status_code == 200
        assert "2024-12-26" in response.data["dates"]
        assert len(response.data["dates"]) == 2
