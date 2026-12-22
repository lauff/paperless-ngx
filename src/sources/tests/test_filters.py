"""Filter documents by source (#142) and path (#169): API parameters, drive list, saved views."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import Permission

from documents.models import Document
from documents.models import SavedView
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources.filters import FILTER_IS_INDEXED
from sources.filters import FILTER_SOURCE_DRIVE_ALL
from sources.filters import FILTER_SOURCE_DRIVE_ANY
from sources.filters import FILTER_SOURCE_DRIVE_NONE
from sources.filters import FILTER_SOURCE_PATH
from sources.filters import SOURCES_RULE_TYPES
from sources.filters import parse_ids
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from rest_framework.test import APIClient

    from sources.models import SourceDrive

pytestmark = pytest.mark.django_db

DOCS = "/api/documents/"
OPTIONS = "/api/sources/filter-options/"


def indexed(*drives: SourceDrive, **kwargs) -> Document:
    """A document with one location in each of ``drives``."""
    document = DocumentFactory(filename=None, **kwargs)
    for drive in drives:
        DocumentLocationFactory(document=document, drive=drive)
    return document


def ids(client: APIClient, query: str) -> set[int]:
    response = client.get(f"{DOCS}?{query}&page_size=100")
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["results"]}


def grant_view(user: User) -> User:
    user.user_permissions.add(Permission.objects.get(codename="view_document"))
    return type(user).objects.get(pk=user.pk)


@pytest.fixture
def library() -> dict:
    """Two drives; documents in a, b, both (duplicate) and none (upload)."""
    a = SourceDriveFactory(name="Business")
    b = SourceDriveFactory(name="Private")
    return {
        "a": a,
        "b": b,
        "in_a": indexed(a, title="in a"),
        "in_b": indexed(b, title="in b"),
        "in_both": indexed(a, b, title="in both"),
        "upload": DocumentFactory(title="upload"),
    }


class TestParseIds:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("1", [1]),
            ("1,2,3", [1, 2, 3]),
            ("", None),
            (None, None),
            ("1,x", None),
            ("a", None),
        ],
    )
    def test_parse(self, value, expected) -> None:
        assert parse_ids(value) == expected


class TestDocumentFilter:
    def test_any(self, admin_client: APIClient, library: dict) -> None:
        a, b = library["a"], library["b"]
        assert ids(admin_client, f"source_drive__id__in={a.pk}") == {
            library["in_a"].pk,
            library["in_both"].pk,
        }
        assert ids(admin_client, f"source_drive__id__in={a.pk},{b.pk}") == {
            library["in_a"].pk,
            library["in_b"].pk,
            library["in_both"].pk,
        }

    def test_any_lists_duplicates_once(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        a, b = library["a"], library["b"]
        response = admin_client.get(f"{DOCS}?source_drive__id__in={a.pk},{b.pk}")
        assert response.json()["count"] == 3
        # two locations of the same document in one drive
        DocumentLocationFactory(document=library["in_a"], drive=a)
        response = admin_client.get(f"{DOCS}?source_drive__id__in={a.pk}")
        assert response.json()["count"] == 2

    def test_all(self, admin_client: APIClient, library: dict) -> None:
        a, b = library["a"], library["b"]
        assert ids(admin_client, f"source_drive__id__all={a.pk},{b.pk}") == {
            library["in_both"].pk,
        }
        assert ids(admin_client, f"source_drive__id__all={a.pk},{a.pk}") == {
            library["in_a"].pk,
            library["in_both"].pk,
        }

    def test_none(self, admin_client: APIClient, library: dict) -> None:
        a, b = library["a"], library["b"]
        assert ids(admin_client, f"source_drive__id__none={a.pk}") == {
            library["in_b"].pk,
            library["upload"].pk,
        }
        assert ids(admin_client, f"source_drive__id__none={a.pk},{b.pk}") == {
            library["upload"].pk,
        }

    def test_is_indexed(self, admin_client: APIClient, library: dict) -> None:
        assert ids(admin_client, "is_indexed=true") == {
            library["in_a"].pk,
            library["in_b"].pk,
            library["in_both"].pk,
        }
        assert ids(admin_client, "is_indexed=false") == {library["upload"].pk}
        assert ids(admin_client, "is_indexed=1") == ids(
            admin_client,
            "is_indexed=true",
        )

    @pytest.mark.parametrize(
        "query",
        [
            "source_drive__id__in=",
            "source_drive__id__in=x",
            "source_drive__id__all=1,x",
            "source_drive__id__none=abc",
            "is_indexed=",
        ],
    )
    def test_malformed_values_are_ignored(
        self,
        admin_client: APIClient,
        library: dict,
        query: str,
    ) -> None:
        assert len(ids(admin_client, query)) == 4

    def test_unknown_drive_matches_nothing(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        assert ids(admin_client, "source_drive__id__in=999999") == set()
        assert len(ids(admin_client, "source_drive__id__none=999999")) == 4

    def test_combines_with_upstream_filters(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        a = library["a"]
        assert ids(
            admin_client,
            f"source_drive__id__in={a.pk}&title__icontains=both",
        ) == {library["in_both"].pk}
        assert (
            ids(
                admin_client,
                f"source_drive__id__in={a.pk}&is_indexed=false",
            )
            == set()
        )

    def test_soft_deleted_locations_do_not_count(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        a = library["a"]
        library["in_both"].source_locations.filter(drive=a).delete()
        assert ids(admin_client, f"source_drive__id__in={a.pk}") == {
            library["in_a"].pk,
        }
        # the location row is only soft-deleted
        assert (
            library["in_both"]
            .source_locations.model.global_objects.filter(
                document=library["in_both"],
                drive=a,
            )
            .exists()
        )

    def test_trashed_documents_stay_hidden(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        a = library["a"]
        library["in_a"].delete()  # to the trash
        assert ids(admin_client, f"source_drive__id__in={a.pk}") == {
            library["in_both"].pk,
        }

    def test_permissions_still_apply(
        self,
        rest_api_client: APIClient,
        library: dict,
    ) -> None:
        a = library["a"]
        user = grant_view(UserFactory())
        other = UserFactory()
        mine = indexed(a, owner=user)
        indexed(a, owner=other)
        rest_api_client.force_authenticate(user)
        # unowned documents are visible, the other user's are not
        assert ids(rest_api_client, f"source_drive__id__in={a.pk}") == {
            library["in_a"].pk,
            library["in_both"].pk,
            mine.pk,
        }

    def test_selection_data_and_id_listing(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        # "select all" in the document list asks for all IDs with the filter
        a = library["a"]
        response = admin_client.get(f"{DOCS}?source_drive__id__in={a.pk}&fields=id")
        assert response.status_code == 200
        assert {row["id"] for row in response.json()["results"]} == {
            library["in_a"].pk,
            library["in_both"].pk,
        }


def at(*locations: tuple[SourceDrive, str], **kwargs) -> Document:
    """A document found at each ``(drive, path)``."""
    document = DocumentFactory(filename=None, **kwargs)
    for drive, path in locations:
        DocumentLocationFactory(
            document=document,
            drive=drive,
            path=path,
            file_name=path.rsplit("/", 1)[-1],
        )
    return document


def by_path(client: APIClient, text: str, **params) -> set[int]:
    return ids(client, urlencode({"source_path": text, **params}))


class TestPathFilter:
    @pytest.mark.parametrize(
        "text",
        [
            "Steuern",
            "steuern",
            "euer",
            "/Steuern/",
            "/Steuern/2024",
            "\\Steuern\\2024",
            "  Steuern ",
            "bescheid.pdf",
        ],
    )
    def test_matches_part_of_the_path(self, admin_client: APIClient, text) -> None:
        drive = SourceDriveFactory()
        hit = at((drive, "/Finanzen/Steuern/2024/Bescheid.pdf"))
        at((drive, "/Finanzen/Bank/Auszug.pdf"))
        DocumentFactory(title="Steuern upload")
        assert by_path(admin_client, text) == {hit.pk}

    def test_slashes_restrict_to_folders(self, admin_client: APIClient) -> None:
        drive = SourceDriveFactory()
        folder = at((drive, "/Steuern/a.pdf"))
        at((drive, "/Post/Steuern.pdf"))
        at((drive, "/Steuern alt/a.pdf"))
        assert by_path(admin_client, "/Steuern/") == {folder.pk}
        assert len(by_path(admin_client, "Steuern")) == 3

    @pytest.mark.parametrize("text", ["übersicht", "ÜBERSICHT", "U\u0308bersicht"])
    @pytest.mark.parametrize("stored", ["Übersicht", "U\u0308bersicht"])
    def test_umlauts(self, admin_client: APIClient, text, stored) -> None:
        hit = at((SourceDriveFactory(), f"/{stored}/a.pdf"))
        assert by_path(admin_client, text) == {hit.pk}

    @pytest.mark.parametrize("text", ["100%", "a_b", "x.y", "(1)", "[neu]"])
    def test_special_characters_are_literal(
        self,
        admin_client: APIClient,
        text,
    ) -> None:
        drive = SourceDriveFactory()
        hit = at((drive, f"/Order/{text}/doc.pdf"))
        at((drive, "/Order/1000/acb/xzy/1/n/doc.pdf"))
        assert by_path(admin_client, text) == {hit.pk}

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # the owner's example: any depth, also directly below the source
            ("/my-onedrive/**/mz23/", {"direct", "deep"}),
            ("/MY-OneDrive/**/MZ23/", {"direct", "deep"}),
            ("\\my-onedrive\\**\\mz23\\", {"direct", "deep"}),
            ("/my-*/**/mz23/", {"direct", "deep"}),
            ("/**/mz23/", {"direct", "deep", "other"}),
            ("mz2?/", {"direct", "deep", "other"}),
            ("/mz23/*.pdf", {"direct", "other"}),
            ("/A/*/mz23/", {"deep"}),
            ("/A/**/x.{pdf,png}", {"deep"}),
            ("mz23*", {"direct", "deep", "other", "similar"}),
            ("mz[0-9]3-*", {"similar"}),
            ("*.docx", set()),
            # without wildcards: contains, optionally after the short name
            ("mz23", {"direct", "deep", "other", "similar"}),
            ("/my-onedrive/", {"direct", "deep", "similar"}),
            ("/my-onedrive", {"direct", "deep", "similar"}),
            ("/my-onedrive/mz23/", {"direct"}),
            ("/my-onedrive/A/B", {"deep"}),
            ("/my-one", set()),
        ],
    )
    def test_wildcards_and_short_name(
        self,
        admin_client: APIClient,
        text,
        expected,
    ) -> None:
        mine = SourceDriveFactory(short_name="my-onedrive")
        nas = SourceDriveFactory(short_name="nas")
        docs = {
            "direct": at((mine, "/mz23/x.pdf")),
            "deep": at((mine, "/A/B/mz23/C/x.pdf")),
            "similar": at((mine, "/mz23-old/x.pdf")),
            "other": at((nas, "/mz23/x.pdf")),
        }
        assert by_path(admin_client, text) == {docs[name].pk for name in expected}

    @pytest.mark.parametrize("text", ["/übers*/", "U\u0308BERS*/"])
    @pytest.mark.parametrize("stored", ["Übersicht", "U\u0308bersicht"])
    def test_wildcards_with_umlauts(
        self,
        admin_client: APIClient,
        text,
        stored,
    ) -> None:
        hit = at((SourceDriveFactory(), f"/{stored}/a.pdf"))
        assert by_path(admin_client, text) == {hit.pk}

    @pytest.mark.parametrize("text", ["*[[:x:]", "*[a&&b]", "*(1)+.$^", "*[]x]"])
    def test_regex_syntax_is_not_interpreted(
        self,
        admin_client: APIClient,
        text,
    ) -> None:
        at((SourceDriveFactory(), "/Order/doc.pdf"))
        assert by_path(admin_client, text) == set()

    @pytest.mark.parametrize(
        "text",
        ["*{a", "*[a", "*[z-a]", "/../*", "*a" * 11, "x" * 256],
    )
    def test_invalid_patterns_are_rejected(
        self,
        admin_client: APIClient,
        text,
    ) -> None:
        response = admin_client.get(DOCS, {"source_path": text})
        assert response.status_code == 400
        assert "source_path" in response.json()

    def test_pattern_and_source_match_in_the_same_location(
        self,
        admin_client: APIClient,
    ) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        document = at((a, "/x/mz23/x.pdf"), (b, "/Other/x.pdf"))
        for mode in ("in", "all"):
            key = f"source_drive__id__{mode}"
            assert by_path(admin_client, "**/mz23/", **{key: a.pk}) == {document.pk}
            assert by_path(admin_client, "**/mz23/", **{key: b.pk}) == set()

    @pytest.mark.parametrize("text", ["", "   "])
    def test_empty_text_does_not_filter(
        self,
        admin_client: APIClient,
        library: dict,
        text,
    ) -> None:
        assert len(by_path(admin_client, text)) == 4
        assert by_path(
            admin_client,
            text,
            source_drive__id__in=library["a"].pk,
        ) == {library["in_a"].pk, library["in_both"].pk}

    def test_path_and_source_match_in_the_same_location(
        self,
        admin_client: APIClient,
    ) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        split = at((a, "/Steuern/x.pdf"), (b, "/Other/x.pdf"))
        both = at((a, "/Steuern/y.pdf"), (b, "/Steuern/y.pdf"))
        at((a, "/Other/z.pdf"))
        for mode in ("in", "all"):
            key = f"source_drive__id__{mode}"
            assert by_path(admin_client, "Steuern", **{key: a.pk}) == {
                split.pk,
                both.pk,
            }
            assert by_path(admin_client, "Steuern", **{key: b.pk}) == {both.pk}
        pair = f"{a.pk},{b.pk}"
        assert by_path(admin_client, "Steuern", source_drive__id__in=pair) == {
            split.pk,
            both.pk,
        }
        assert by_path(admin_client, "Steuern", source_drive__id__all=pair) == {
            both.pk,
        }

    def test_excluded_source_and_not_indexed(self, admin_client: APIClient) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        at((a, "/Steuern/x.pdf"))
        in_b = at((b, "/Steuern/y.pdf"))
        assert by_path(admin_client, "Steuern", source_drive__id__none=a.pk) == {
            in_b.pk,
        }
        assert by_path(admin_client, "Steuern", is_indexed="false") == set()

    def test_duplicates_are_listed_once(self, admin_client: APIClient) -> None:
        drive = SourceDriveFactory()
        at((drive, "/Steuern/x.pdf"), (drive, "/Steuern/copy.pdf"))
        response = admin_client.get(f"{DOCS}?source_path=steuern")
        assert response.json()["count"] == 1

    def test_soft_deleted_locations_do_not_count(
        self,
        admin_client: APIClient,
    ) -> None:
        document = at((SourceDriveFactory(), "/Steuern/x.pdf"))
        document.source_locations.all().delete()
        assert by_path(admin_client, "Steuern") == set()

    def test_combines_with_upstream_filters_and_permissions(
        self,
        rest_api_client: APIClient,
    ) -> None:
        drive = SourceDriveFactory()
        user = grant_view(UserFactory())
        mine = at((drive, "/Steuern/a.pdf"), title="alpha", owner=user)
        at((drive, "/Steuern/b.pdf"), title="beta", owner=user)
        at((drive, "/Steuern/c.pdf"), title="alpha", owner=UserFactory())
        rest_api_client.force_authenticate(user)
        assert by_path(rest_api_client, "steuern", title__icontains="alpha") == {
            mine.pk,
        }


class TestFilterOptions:
    def test_lists_drives_with_counts(
        self,
        admin_client: APIClient,
        library: dict,
    ) -> None:
        empty = SourceDriveFactory(name="Empty")
        response = admin_client.get(OPTIONS)
        assert response.status_code == 200
        by_id = {row["id"]: row for row in response.json()}
        assert by_id[library["a"].pk]["document_count"] == 2
        assert by_id[library["b"].pk]["document_count"] == 2
        assert by_id[empty.pk]["document_count"] == 0
        assert set(by_id[library["a"].pk]) == {
            "id",
            "name",
            "short_name",
            "kind",
            "account_name",
            "document_count",
        }
        assert by_id[library["a"].pk]["name"] == "Business"

    def test_counts_documents_not_locations(self, admin_client: APIClient) -> None:
        drive = SourceDriveFactory()
        document = indexed(drive, drive)
        assert document.source_locations.count() == 2
        rows = admin_client.get(OPTIONS).json()
        assert next(r for r in rows if r["id"] == drive.pk)["document_count"] == 1

    def test_trashed_documents_not_counted(self, admin_client: APIClient) -> None:
        drive = SourceDriveFactory()
        indexed(drive)
        indexed(drive).delete()
        rows = admin_client.get(OPTIONS).json()
        assert next(r for r in rows if r["id"] == drive.pk)["document_count"] == 1

    def test_counts_only_visible_documents(
        self,
        rest_api_client: APIClient,
    ) -> None:
        drive = SourceDriveFactory()
        user = grant_view(UserFactory())
        indexed(drive, owner=user)
        indexed(drive, owner=None)
        indexed(drive, owner=UserFactory())
        rest_api_client.force_authenticate(user)
        response = rest_api_client.get(OPTIONS)
        assert response.status_code == 200
        assert response.json()[0]["document_count"] == 2

    def test_requires_view_permission(self, rest_api_client: APIClient) -> None:
        assert rest_api_client.get(OPTIONS).status_code in (401, 403)
        rest_api_client.force_authenticate(UserFactory())
        assert rest_api_client.get(OPTIONS).status_code == 403

    def test_no_drives(self, admin_client: APIClient) -> None:
        assert admin_client.get(OPTIONS).json() == []


class TestSavedViews:
    def test_rule_types_do_not_collide_with_upstream(self) -> None:
        from documents.models import SavedViewFilterRule

        upstream = {value for value, _ in SavedViewFilterRule.RULE_TYPES}
        ours = {value for value, _ in SOURCES_RULE_TYPES}
        assert not upstream & ours
        assert min(ours) >= 1000
        assert ours == {
            FILTER_SOURCE_DRIVE_ALL,
            FILTER_SOURCE_DRIVE_ANY,
            FILTER_SOURCE_DRIVE_NONE,
            FILTER_IS_INDEXED,
            FILTER_SOURCE_PATH,
        }

    def test_save_and_load(self, admin_client: APIClient) -> None:
        rules = [
            {"rule_type": FILTER_SOURCE_DRIVE_ANY, "value": "3"},
            {"rule_type": FILTER_SOURCE_DRIVE_ALL, "value": "4"},
            {"rule_type": FILTER_SOURCE_DRIVE_NONE, "value": "5"},
            {"rule_type": FILTER_IS_INDEXED, "value": "false"},
            {"rule_type": FILTER_SOURCE_PATH, "value": "/Steuern/"},
            {"rule_type": 0, "value": "invoice"},
        ]
        response = admin_client.post(
            "/api/saved_views/",
            {
                "name": "Business",
                "show_on_dashboard": False,
                "show_in_sidebar": True,
                "sort_field": "created",
                "filter_rules": rules,
            },
            format="json",
        )
        assert response.status_code == 201, response.content
        view = SavedView.objects.get(pk=response.json()["id"])
        assert view.filter_rules.count() == 6
        loaded = admin_client.get(f"/api/saved_views/{view.pk}/").json()
        assert sorted(
            (r["rule_type"], r["value"]) for r in loaded["filter_rules"]
        ) == sorted((r["rule_type"], r["value"]) for r in rules)

    def test_unknown_rule_type_still_rejected(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            "/api/saved_views/",
            {
                "name": "Bad",
                "show_on_dashboard": False,
                "show_in_sidebar": False,
                "filter_rules": [{"rule_type": 999, "value": "x"}],
            },
            format="json",
        )
        assert response.status_code == 400
