"""Admin pages work and never show credentials."""

from __future__ import annotations

import pytest
from django.test import Client

from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import IgnoredItemFactory
from sources.testing.factories import PathRuleFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SyncStateFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_web(admin_user) -> Client:
    client = Client()
    client.force_login(admin_user)
    return client


class TestAdmin:
    @pytest.mark.parametrize(
        "model",
        [
            "sourceaccount",
            "sourcedrive",
            "syncstate",
            "documentlocation",
            "ignoreditem",
        ],
    )
    def test_changelist(self, admin_web: Client, model: str) -> None:
        SyncStateFactory()
        DocumentLocationFactory()
        IgnoredItemFactory()
        PathRuleFactory()
        response = admin_web.get(f"/admin/sources/{model}/")
        assert response.status_code == 200

    def test_account_change_page_hides_credentials(self, admin_web: Client) -> None:
        account = SourceAccountFactory()
        account.credentials = {"refresh_token": "never-show-me"}
        account.save()
        response = admin_web.get(f"/admin/sources/sourceaccount/{account.pk}/change/")
        assert response.status_code == 200
        body = response.content.decode()
        assert "never-show-me" not in body
        assert account.encrypted_credentials not in body
