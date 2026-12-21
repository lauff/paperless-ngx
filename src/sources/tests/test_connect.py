"""Optional adapter hooks for preview and connecting accounts (#53, #54)."""

from __future__ import annotations

import dataclasses

import pytest

from sources.adapters import Capabilities
from sources.adapters import SourceAdapter
from sources.connect import AccountInfo
from sources.connect import AuthStart
from sources.connect import AvailableDrive
from sources.connect import FolderEntry
from sources.exceptions import ConnectNotSupported
from sources.exceptions import PreviewNotSupported
from sources.exceptions import SourceError
from sources.tests.test_adapters import MinimalAdapter


class TestCapabilityDefaults:
    def test_new_flags_default_to_false(self) -> None:
        caps = Capabilities()
        assert caps.preview is False
        assert caps.interactive_auth is False

    def test_base_adapter_declares_no_optional_features(self) -> None:
        assert SourceAdapter.capabilities.preview is False
        assert SourceAdapter.capabilities.interactive_auth is False


class TestBaseDefaultsRaise:
    def test_list_paths(self) -> None:
        adapter = MinimalAdapter(object())
        with pytest.raises(PreviewNotSupported):
            list(adapter.list_paths())

    @pytest.mark.parametrize(
        ("method", "kwargs"),
        [
            ("start_auth", {"redirect_uri": "https://x/cb", "state": "s"}),
            (
                "finish_auth",
                {"redirect_uri": "https://x/cb", "params": {}, "session_data": {}},
            ),
            (
                "admin_consent_url",
                {"redirect_uri": "https://x/cb", "state": "s", "tenant": "t"},
            ),
        ],
    )
    def test_auth_class_methods(self, method: str, kwargs: dict) -> None:
        with pytest.raises(ConnectNotSupported) as exc_info:
            getattr(MinimalAdapter, method)(**kwargs)
        assert str(exc_info.value) == MinimalAdapter.type_key

    def test_discovery_class_methods(self) -> None:
        with pytest.raises(ConnectNotSupported):
            MinimalAdapter.list_available_drives(object())
        with pytest.raises(ConnectNotSupported):
            MinimalAdapter.list_folders(object(), "drive-id", "/")

    def test_web_url_defaults_to_none(self) -> None:
        from sources.adapters import SourceItem

        adapter = MinimalAdapter(object())
        assert adapter.web_url(SourceItem(external_id="1", path="/a.pdf")) is None

    def test_new_exceptions_are_source_errors(self) -> None:
        assert issubclass(PreviewNotSupported, SourceError)
        assert issubclass(ConnectNotSupported, SourceError)


class TestConnectDataClasses:
    def test_account_info_hides_credentials_in_repr(self) -> None:
        info = AccountInfo(
            name="Markus",
            kind="personal",
            username="m@example.com",
            credentials={"refresh_token": "secret-token"},
        )
        assert "secret-token" not in repr(info)
        assert info.tenant_id == ""

    def test_frozen(self) -> None:
        start = AuthStart(authorize_url="https://login/authorize")
        assert start.session_data == {}
        with pytest.raises(dataclasses.FrozenInstanceError):
            start.authorize_url = "x"  # type: ignore[misc]

    def test_defaults(self) -> None:
        drive = AvailableDrive(external_id="b!1", name="OneDrive", kind="onedrive")
        assert drive.web_url == ""
        assert drive.site_name == ""
        assert FolderEntry(name="Scans", path="/Scans").path == "/Scans"
