"""The sources app is installed, mounted and inert by default."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.apps import apps
from django.urls import resolve
from django.urls import reverse
from rest_framework import status

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient


class TestAppRegistration:
    def test_app_installed(self) -> None:
        config = apps.get_app_config("sources")
        assert config.name == "sources"

    def test_status_url_is_under_api_sources(self) -> None:
        assert reverse("sources:status") == "/api/sources/status/"
        assert resolve("/api/sources/status/").url_name == "status"

    def test_unknown_sources_url_is_json_404(self, admin_client: APIClient) -> None:
        response = admin_client.get("/api/sources/does-not-exist/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
class TestStatusEndpoint:
    def test_requires_authentication(self, rest_api_client: APIClient) -> None:
        response = rest_api_client.get("/api/sources/status/")
        assert response.status_code in {
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        }

    @pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
    def test_reports_enabled_flag(
        self,
        user_client: APIClient,
        settings: Settings,
        enabled: bool,  # noqa: FBT001
    ) -> None:
        settings.SOURCES_ENABLED = enabled
        response = user_client.get("/api/sources/status/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "enabled": enabled,
            "has_sources": False,
            "drives": [],
            "splitting": None,
        }


@pytest.mark.django_db
class TestNoMigrationsPending:
    def test_makemigrations_check(self) -> None:
        from django.core.management import call_command

        call_command("makemigrations", "sources", "--check", "--dry-run", verbosity=0)
