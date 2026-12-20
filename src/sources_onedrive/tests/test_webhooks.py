"""Change notifications: subscriptions, renewal, endpoint (#30)."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest
from django.core.cache import cache

from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory
from sources_onedrive import tasks
from sources_onedrive import webhooks

if TYPE_CHECKING:
    from django.test import Client
    from pytest_django.fixtures import Settings

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import GraphMock

pytestmark = pytest.mark.django_db

HOOK = "https://paperless.example.com/api/sources/onedrive/webhook/"
URL = "/api/sources/onedrive/webhook/"


@pytest.fixture(autouse=True)
def _webhooks(settings: Settings) -> None:
    settings.SOURCES_ENABLED = True
    settings.SOURCES_ONEDRIVE_WEBHOOK_URL = HOOK
    cache.clear()


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    from sources import tasks as sources_tasks

    monkeypatch.setattr(
        sources_tasks.sync_drive,
        "apply_async",
        lambda **kwargs: calls.append(kwargs),
    )
    return calls


def make_drive(fake: FakeAccount, **kwargs) -> SourceDrive:
    account = SourceAccountFactory(adapter_type="onedrive", username=fake.upn)
    account.credentials = {
        "refresh_token": fake.refresh_token,
        "token_tenant": "common",
    }
    account.save()
    return SourceDriveFactory(
        account=account,
        kind=SourceDrive.Kind.ONEDRIVE,
        external_id=fake.drive.id,
        **kwargs,
    )


def notify(client: Client, drive_pk, state: str, **extra):
    body = {
        "value": [
            {
                "subscriptionId": "s",
                "clientState": state,
                "changeType": "updated",
                "resource": "drives/x/root",
                **extra,
            },
        ],
    }
    return client.post(
        f"{URL}?drive={drive_pk}",
        data=json.dumps(body),
        content_type="application/json",
    )


class TestSubscriptions:
    def test_create(self, graph_httpx: GraphMock, graph_account: FakeAccount) -> None:
        drive = make_drive(graph_account)
        assert webhooks.ensure_subscription(drive) == "created"
        (sub,) = graph_httpx.subscriptions.values()
        assert sub["changeType"] == "updated"
        assert sub["resource"] == f"/drives/{graph_account.drive.id}/root"
        assert sub["clientState"] == webhooks.client_state(drive.pk)
        query = parse_qs(urlsplit(sub["notificationUrl"]).query)
        assert query == {"drive": [str(drive.pk)]}
        assert sub["notificationUrl"].startswith(HOOK)
        expires = datetime.fromisoformat(
            sub["expirationDateTime"].replace("Z", "+00:00"),
        )
        assert timedelta(days=28) < expires - datetime.now(UTC) < timedelta(days=29.4)

    def test_valid_subscription_is_kept(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        graph_httpx.requests.clear()
        assert webhooks.ensure_subscription(drive) == "ok"
        assert not any("subscriptions" in r.url.path for r in graph_httpx.requests)

    def test_renewed_before_expiry(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        later = datetime.now(UTC) + timedelta(days=27)
        assert webhooks.ensure_subscription(drive, now=later) == "renewed"
        (sub,) = graph_httpx.subscriptions.values()
        expires = datetime.fromisoformat(
            sub["expirationDateTime"].replace("Z", "+00:00"),
        )
        assert expires > later + timedelta(days=28)

    def test_recreated_when_graph_lost_it(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        graph_httpx.subscriptions.clear()
        later = datetime.now(UTC) + timedelta(days=28)
        assert webhooks.ensure_subscription(drive, now=later) == "created"
        assert len(graph_httpx.subscriptions) == 1

    def test_recreated_after_expiry(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        graph_httpx.subscriptions.clear()  # Graph drops expired subscriptions
        much_later = datetime.now(UTC) + timedelta(days=40)
        assert webhooks.ensure_subscription(drive, now=much_later) == "created"

    def test_url_change_replaces_subscription(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        settings: Settings,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        old = set(graph_httpx.subscriptions)
        settings.SOURCES_ONEDRIVE_WEBHOOK_URL = (
            "https://new.example.com/api/sources/onedrive/webhook/"
        )
        assert webhooks.ensure_subscription(drive) == "created"
        assert not old & set(graph_httpx.subscriptions)
        assert len(graph_httpx.subscriptions) == 1

    def test_disabled_without_url(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        settings: Settings,
    ) -> None:
        settings.SOURCES_ONEDRIVE_WEBHOOK_URL = ""
        assert webhooks.ensure_subscription(make_drive(graph_account)) == "disabled"
        assert graph_httpx.subscriptions == {}

    def test_remove(self, graph_httpx: GraphMock, graph_account: FakeAccount) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        assert webhooks.remove_subscription(drive)
        assert graph_httpx.subscriptions == {}
        assert not webhooks.remove_subscription(drive)

    def test_state_survives_full_resync(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account)
        webhooks.ensure_subscription(drive)
        adapter = drive.get_adapter()
        adapter.changes(None)  # clears the tree
        assert webhooks.load_state(adapter) is not None
        adapter.close()


class TestRenewTask:
    def test_handles_all_drives(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        graph_business_account: FakeAccount,
    ) -> None:
        active = make_drive(graph_account)
        inactive = make_drive(graph_business_account, active=False)
        webhooks.ensure_subscription(inactive)  # left over from when it was active
        reauth = make_drive(graph_account, root_path="/Other")
        reauth.account.status = SourceAccount.Status.REAUTH_REQUIRED
        reauth.account.save()
        SourceDriveFactory()  # other adapter type: ignored
        counts = tasks.renew_subscriptions()
        assert counts == {"created": 1, "removed": 1}
        (sub,) = graph_httpx.subscriptions.values()
        assert sub["notificationUrl"].endswith(f"drive={active.pk}")

    def test_errors_are_counted_not_raised(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        make_drive(graph_account)
        graph_httpx.revoke(graph_account)
        assert tasks.renew_subscriptions() == {"errors": 1}

    def test_noop_when_disabled(
        self,
        settings: Settings,
        graph_account: FakeAccount,
    ) -> None:
        make_drive(graph_account)
        settings.SOURCES_ONEDRIVE_WEBHOOK_URL = ""
        assert tasks.renew_subscriptions() == {}
        settings.SOURCES_ONEDRIVE_WEBHOOK_URL = HOOK
        settings.SOURCES_ENABLED = False
        assert tasks.renew_subscriptions() == {}


class TestEndpoint:
    def test_validation_handshake(self, client: Client) -> None:
        response = client.post(f"{URL}?validationToken=Validation%3A%20abc%20123")
        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")
        assert response.content == b"Validation: abc 123"

    def test_validation_token_too_long(self, client: Client) -> None:
        response = client.post(f"{URL}?validationToken={'x' * 2000}")
        assert response.status_code == 400

    def test_valid_notification_queues_sync(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
    ) -> None:
        drive = make_drive(graph_account)
        response = notify(client, drive.pk, webhooks.client_state(drive.pk))
        assert response.status_code == 202
        assert len(queued) == 1
        assert queued[0]["args"] == [drive.pk]
        assert queued[0]["countdown"] == webhooks.DEBOUNCE_SECONDS

    def test_burst_is_debounced(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
    ) -> None:
        drive = make_drive(graph_account)
        for _ in range(5):
            notify(client, drive.pk, webhooks.client_state(drive.pk))
        assert len(queued) == 1

    @pytest.mark.parametrize("state", ["wrong", "", None])
    def test_invalid_client_state_is_rejected(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
        state,
    ) -> None:
        drive = make_drive(graph_account)
        response = notify(client, drive.pk, state)
        assert response.status_code == 403
        assert queued == []

    def test_client_state_of_other_drive_is_rejected(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
    ) -> None:
        a = make_drive(graph_account)
        b = make_drive(graph_account, root_path="/B")
        assert notify(client, b.pk, webhooks.client_state(a.pk)).status_code == 403
        assert queued == []

    def test_client_state_depends_on_secret(self, settings: Settings) -> None:
        before = webhooks.client_state(1)
        settings.SOURCES_SECRET_KEY = "another key"
        assert webhooks.client_state(1) != before

    @pytest.mark.parametrize(
        ("query", "body"),
        [
            ("", b"{}"),
            ("?drive=abc", b"{}"),
            ("?drive=1", b"not json"),
        ],
    )
    def test_bad_requests(self, client: Client, query: str, body: bytes) -> None:
        response = client.post(
            f"{URL}{query}",
            data=body,
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_get_not_allowed(self, client: Client) -> None:
        assert client.get(URL).status_code == 405

    def test_inactive_drive_is_acknowledged_without_sync(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
    ) -> None:
        drive = make_drive(graph_account, active=False)
        assert (
            notify(client, drive.pk, webhooks.client_state(drive.pk)).status_code == 202
        )
        assert queued == []

    def test_sources_disabled(
        self,
        client: Client,
        graph_account: FakeAccount,
        queued: list[dict],
        settings: Settings,
    ) -> None:
        settings.SOURCES_ENABLED = False
        drive = make_drive(graph_account)
        assert (
            notify(client, drive.pk, webhooks.client_state(drive.pk)).status_code == 202
        )
        assert queued == []

    def test_no_authentication_needed_and_no_csrf(
        self,
        graph_account: FakeAccount,
        queued: list[dict],
    ) -> None:
        from django.test import Client as DjangoClient

        strict = DjangoClient(enforce_csrf_checks=True)
        drive = make_drive(graph_account)
        response = notify(strict, drive.pk, webhooks.client_state(drive.pk))
        assert response.status_code == 202


class TestBeatSchedule:
    def test_entry_only_with_webhook_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import paperless.settings.sources as mod

        monkeypatch.setattr(mod, "SOURCES_ENABLED", True)
        monkeypatch.setattr(mod, "SOURCES_ONEDRIVE_WEBHOOK_URL", HOOK)
        schedule = mod.parse_sources_beat_schedule("*/5 * * * *")
        assert schedule["Renew OneDrive webhook subscriptions"]["task"] == (
            "sources_onedrive.tasks.renew_subscriptions"
        )
        assert "Sync external sources" in schedule
        assert (
            "Renew OneDrive webhook subscriptions"
            in mod.parse_sources_beat_schedule(
                "disable",
            )
        )
        monkeypatch.setattr(mod, "SOURCES_ONEDRIVE_WEBHOOK_URL", "")
        assert "Renew OneDrive webhook subscriptions" not in (
            mod.parse_sources_beat_schedule("*/5 * * * *")
        )

    def test_task_name_resolves(self) -> None:
        from celery import current_app

        assert "sources_onedrive.tasks.renew_subscriptions" in current_app.tasks
