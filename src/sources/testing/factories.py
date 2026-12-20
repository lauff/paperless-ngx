"""factory_boy factories for the sources models."""

from __future__ import annotations

import factory

from paperless_testing.factories import DocumentFactory
from paperless_testing.typed_factory import TypedModelFactory
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SyncState


class SourceAccountFactory(TypedModelFactory[SourceAccount]):
    class Meta:
        model = SourceAccount

    adapter_type = "dummy"
    name = factory.Sequence(lambda n: f"Account {n}")
    kind = SourceAccount.Kind.OTHER


class SourceDriveFactory(TypedModelFactory[SourceDrive]):
    class Meta:
        model = SourceDrive

    account = factory.SubFactory(SourceAccountFactory)
    kind = SourceDrive.Kind.OTHER
    external_id = factory.Sequence(lambda n: f"drive-{n}")
    name = factory.Sequence(lambda n: f"Drive {n}")
    short_name = factory.Sequence(lambda n: f"drive{n}")


class SyncStateFactory(TypedModelFactory[SyncState]):
    class Meta:
        model = SyncState

    drive = factory.SubFactory(SourceDriveFactory)


class DocumentLocationFactory(TypedModelFactory[DocumentLocation]):
    class Meta:
        model = DocumentLocation

    document = factory.SubFactory(DocumentFactory, filename=None)
    drive = factory.SubFactory(SourceDriveFactory)
    external_id = factory.Sequence(lambda n: f"item-{n}")
    path = factory.Sequence(lambda n: f"/Folder/file-{n}.pdf")
    size = 1234
    sha256 = factory.Faker("sha256")


class PathRuleFactory(TypedModelFactory[PathRule]):
    class Meta:
        model = PathRule

    drive = factory.SubFactory(SourceDriveFactory)
    kind = PathRule.Kind.INCLUDE
    expression = "*.pdf"
    original = factory.SelfAttribute("expression")


class IgnoredItemFactory(TypedModelFactory[IgnoredItem]):
    class Meta:
        model = IgnoredItem

    drive = factory.SubFactory(SourceDriveFactory)
    external_id = factory.Sequence(lambda n: f"ignored-{n}")
    path = factory.Sequence(lambda n: f"/Photos/img-{n}.jpg")
