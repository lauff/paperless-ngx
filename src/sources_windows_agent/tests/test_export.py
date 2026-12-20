"""Windows agent tables in exports (#41): PCs without tokens, shares kept."""

from __future__ import annotations

import pytest
from django.core import serializers

from paperless_testing.factories import UserFactory
from sources import export as sources_export
from sources_windows_agent import services
from sources_windows_agent.models import AgentDevice


def test_agent_models_are_covered() -> None:
    assert "sources_windows_agent" in sources_export.SOURCE_APPS
    assert {
        "sources_windows_agent.agentdevice",
        "sources_windows_agent.agentshare",
    } <= sources_export.EXPORTED_MODELS
    assert "sources_windows_agent.pairingcode" in sources_export.NOT_EXPORTED_MODELS


SHARE = {
    "share_id": "s-docs",
    "name": "Documents",
    "native_root": "D:\\Documents",
    "file_system": "NTFS",
    "uploads_allowed": False,
}


@pytest.mark.django_db
def test_device_is_exported_without_token_and_can_pair_again() -> None:
    admin = UserFactory.create(is_staff=True, is_superuser=True)
    code = services.create_pairing_code(admin)
    pairing = services.pair(code=code.code, device_id="d-pc", device_name="PC")
    services.update_shares(pairing.device, [SHARE])
    AgentDevice.objects.filter(pk=pairing.device.pk).update(online=True)
    querysets = sources_export.manifest_querysets()
    records = [
        record
        for section in ("windows_agent_devices", "windows_agent_shares")
        for record in serializers.serialize(
            "python",
            querysets[section],
        )
    ]
    for record in records:
        sources_export.prepare_record(record)
    (device_record,) = [r for r in records if r["model"].endswith("agentdevice")]
    fields = device_record["fields"]
    assert fields["token_hash"] == ""
    assert fields["previous_token_hash"] == ""
    assert fields["previous_token_valid_until"] is None
    assert fields["online"] is False
    assert fields["connected_since"] is None
    assert [
        r["fields"]["share_id"] for r in records if r["model"].endswith("agentshare")
    ] == [
        "s-docs",
    ]

    # what an import restores: a PC that must be paired again …
    for obj in serializers.deserialize("python", records):
        obj.save()
    device = AgentDevice.objects.get(pk=pairing.device.pk)
    assert device.is_revoked
    assert services.authenticate_token(pairing.token) is None
    # … and pairing it again (same device ID) keeps its account and shares
    code = services.create_pairing_code(admin)
    again = services.pair(code=code.code, device_id=device.device_id, device_name="PC")
    assert not again.created
    assert again.device.account_id == device.account_id
    assert again.device.shares.count() == 1
