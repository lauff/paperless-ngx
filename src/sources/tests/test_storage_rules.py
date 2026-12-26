"""Rules of the storage paths: conditions, order, upstream's fields (#214)."""

from __future__ import annotations

import datetime
import json
from typing import TYPE_CHECKING
from typing import Any

import numpy as np
import pytest

from documents.matching import matches
from documents.models import CustomField
from documents.models import Document
from documents.models import MatchingModel
from documents.models import StoragePath
from paperless_testing.factories import CorrespondentFactory
from paperless_testing.factories import CustomFieldFactory
from paperless_testing.factories import CustomFieldInstanceFactory
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import DocumentTypeFactory
from paperless_testing.factories import TagFactory
from paperless_testing.factories import UserFactory
from sources import storage_rules
from sources.models import StoragePathRule
from sources.storage_rules import Rules

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db

ALWAYS = StoragePathRule.Assignment.ALWAYS
LEARNED = StoragePathRule.Assignment.LEARNED


def make_path(
    name: str,
    filter: dict[str, Any] | None = None,
    assignment: str = ALWAYS,
    *,
    enabled: bool = True,
    **values: Any,
) -> StoragePath:
    storage_path = StoragePath.objects.create(name=name, path=name, **values)
    storage_rules.change(
        storage_path,
        {"enabled": enabled, "assignment": assignment, "filter": filter or {}},
    )
    storage_path.refresh_from_db()
    return storage_path


def text(value: str, algorithm: int = MatchingModel.MATCH_ANY, **values: Any) -> dict:
    return {"text": value, "algorithm": algorithm, "insensitive": True} | values


class FakeModel:
    def __init__(self, probabilities: dict[int, float]) -> None:
        self.classes_ = np.array(sorted(probabilities))
        self.probabilities = [probabilities[pk] for pk in sorted(probabilities)]

    def predict_proba(self, _x: Any) -> np.ndarray:
        return np.array([self.probabilities])


class FakeClassifier:
    """Answers with fixed probabilities for each storage path."""

    def __init__(
        self,
        probabilities: dict[StoragePath | int, float] | None,
    ) -> None:
        self.storage_path_classifier = (
            FakeModel(
                {getattr(k, "pk", k): v for k, v in probabilities.items()},
            )
            if probabilities is not None
            else None
        )

    def _vectorize(self, content: str) -> str:
        return content


def decide(
    document: Document,
    classifier: FakeClassifier | None = None,
    **kwargs: Any,
) -> StoragePath | None:
    rule = Rules().decide(document, lambda: classifier, **kwargs)  # type: ignore[arg-type,return-value]
    return rule.storage_path if rule else None


class TestConditions:
    @pytest.mark.parametrize("name", ["content", "title", "original_filename"])
    def test_text(self, name: str) -> None:
        key = "filename" if name == "original_filename" else name
        hit = DocumentFactory(**{name: "2024 Invoice ACME"})
        miss = DocumentFactory(**{name: "2024 letter"})
        path = make_path("a", {key: text("invoice")})
        assert decide(hit) == path
        assert decide(miss) is None

    def test_text_is_missing(self) -> None:
        make_path("a", {"filename": text("invoice")})
        assert decide(DocumentFactory(original_filename=None)) is None

    @pytest.mark.parametrize("filename", ["2024_invoice_1.pdf", "2024-invoice.pdf"])
    def test_words_in_file_names(self, filename: str) -> None:
        path = make_path("a", {"filename": text("invoice")})
        assert decide(DocumentFactory(original_filename=filename)) == path

    def test_expression_sees_the_file_name_as_it_is(self) -> None:
        path = make_path(
            "a",
            {"filename": text(r"^\d+_inv", MatchingModel.MATCH_REGEX)},
        )
        assert decide(DocumentFactory(original_filename="2024_inv.pdf")) == path

    def test_case_sensitive(self) -> None:
        path = make_path("a", {"title": text("ACME", insensitive=False)})
        assert decide(DocumentFactory(title="acme")) is None
        assert decide(DocumentFactory(title="ACME")) == path

    @pytest.mark.parametrize(
        ("key", "field", "factory"),
        [
            ("correspondents", "correspondent", CorrespondentFactory),
            ("document_types", "document_type", DocumentTypeFactory),
        ],
    )
    def test_objects(self, key: str, field: str, factory: Any) -> None:
        a, b = factory(), factory()
        documents = [DocumentFactory(**{field: value}) for value in (a, b, None)]

        def hits(condition: dict[str, Any]) -> list[bool]:
            StoragePath.objects.all().delete()
            make_path("p", {key: condition})
            return [decide(document) is not None for document in documents]

        assert hits({"match": "any", "ids": [a.pk]}) == [True, False, False]
        assert hits({"match": "none", "ids": [a.pk]}) == [False, True, True]
        assert hits({"match": "empty", "ids": []}) == [False, False, True]

    def test_owner(self) -> None:
        user = UserFactory(is_superuser=True)
        path = make_path("p", {"owners": {"match": "any", "ids": [user.pk]}})
        assert decide(DocumentFactory(owner=user)) == path
        assert decide(DocumentFactory()) is None

    def test_tags(self) -> None:
        a, b, c = TagFactory(), TagFactory(), TagFactory()
        document = DocumentFactory()
        document.tags.add(a, b)

        def hit(**condition: list[int]) -> bool:
            StoragePath.objects.all().delete()
            make_path("p", {"tags": condition})
            return decide(document) is not None

        assert hit(any=[a.pk, c.pk])
        assert not hit(any=[c.pk])
        assert hit(all=[a.pk, b.pk])
        assert not hit(all=[a.pk, c.pk])
        assert hit(none=[c.pk])
        assert not hit(none=[a.pk])
        assert not hit(all=[a.pk], none=[b.pk])

    def test_created(self) -> None:
        document = DocumentFactory(created=datetime.date(2024, 5, 1))

        def hit(**condition: str) -> bool:
            StoragePath.objects.all().delete()
            make_path("p", {"created": condition})
            return decide(document) is not None

        assert hit(**{"from": "2024-05-01"})
        assert not hit(**{"from": "2024-05-02"})
        assert hit(to="2024-05-01")
        assert not hit(to="2024-04-30")
        assert hit(**{"from": "2024-01-01", "to": "2024-12-31"})
        # As it is while a document is added
        document.created = datetime.datetime(2024, 5, 1, 12, tzinfo=datetime.UTC)  # type: ignore[assignment]
        assert hit(**{"from": "2024-05-01", "to": "2024-05-01"})

    def test_custom_fields(self) -> None:
        field = CustomFieldFactory(data_type=CustomField.FieldDataType.STRING)
        hit, miss = DocumentFactory(), DocumentFactory()
        CustomFieldInstanceFactory(document=hit, field=field, value_text="house")
        path = make_path(
            "p",
            {"custom_fields": json.dumps([field.pk, "exact", "house"])},
        )
        assert decide(hit) == path
        assert decide(miss) is None
        # A deleted field never widens the filter
        field.delete()
        assert decide(hit) is None

    def test_all_conditions_have_to_match(self) -> None:
        correspondent = CorrespondentFactory()
        path = make_path(
            "p",
            {
                "content": text("invoice"),
                "correspondents": {"match": "any", "ids": [correspondent.pk]},
            },
        )
        both = DocumentFactory(content="invoice", correspondent=correspondent)
        assert decide(both) == path
        assert decide(DocumentFactory(content="invoice")) is None
        assert decide(DocumentFactory(correspondent=correspondent)) is None

    def test_deleted_objects_match_nothing(self) -> None:
        correspondent = CorrespondentFactory()
        make_path(
            "p",
            {"correspondents": {"match": "any", "ids": [correspondent.pk]}},
        )
        document = DocumentFactory(correspondent=correspondent)
        correspondent.delete()
        document.refresh_from_db()
        assert decide(document) is None


class TestOrder:
    def test_first_rule_that_applies_wins(self) -> None:
        a = make_path("a", {"title": text("tax")})
        b = make_path("b", {"title": text("notice")})
        document = DocumentFactory(title="tax notice")
        assert decide(document) == a
        storage_rules.reorder([b.pk, a.pk])
        assert decide(document) == b

    def test_switched_off(self) -> None:
        make_path("a", enabled=False)
        assert not Rules()
        b = make_path("b")
        assert decide(DocumentFactory()) == b

    def test_always_above_learned(self) -> None:
        a = make_path("a", {"title": text("tax")})
        b = make_path("b", assignment=LEARNED)
        classifier = FakeClassifier({b: 0.99, -1: 0.01})
        assert decide(DocumentFactory(title="tax"), classifier) == a
        assert decide(DocumentFactory(title="other"), classifier) == b

    def test_learned_above_always(self) -> None:
        a = make_path("a", assignment=LEARNED)
        b = make_path("b")
        document = DocumentFactory()
        assert decide(document, FakeClassifier({a: 0.9, -1: 0.1})) == a
        assert decide(document, FakeClassifier({a: 0.1, -1: 0.9})) == b
        assert decide(document) == b

    def test_order_does_not_matter_among_learned(self) -> None:
        """The classifier picks one of them; then the list is gone through."""
        a = make_path("a", assignment=LEARNED)
        between = make_path("between", {"title": text("tax")})
        b = make_path("b", assignment=LEARNED)
        classifier = FakeClassifier({a: 0.1, b: 0.8, -1: 0.1})
        assert decide(DocumentFactory(title="x"), classifier) == b
        assert decide(DocumentFactory(title="tax"), classifier) == between

    def test_classifier_is_loaded_only_if_it_matters(self) -> None:
        def fail() -> None:
            raise AssertionError

        a = make_path("a", {"title": text("tax")})
        make_path("b", {"title": text("tax")}, LEARNED)
        rule = Rules().decide(DocumentFactory(title="tax"), fail)  # type: ignore[arg-type]
        assert rule is not None
        assert rule.storage_path == a
        assert Rules().decide(DocumentFactory(title="x"), fail) is None  # type: ignore[arg-type]

    def test_storage_path_the_owner_may_not_see(self) -> None:
        owner, other = UserFactory(), UserFactory()
        everyone = make_path("everyone")
        theirs = make_path("theirs", owner=other)
        storage_rules.reorder([theirs.pk, everyone.pk])
        assert decide(DocumentFactory(owner=owner)) == everyone
        assert decide(DocumentFactory(owner=other)) == theirs
        assert decide(DocumentFactory()) == theirs


class TestLearned:
    @pytest.fixture(autouse=True)
    def _threshold(self, settings: SettingsWrapper) -> None:
        settings.CLASSIFIER_MATCH_THRESHOLD = 0.6

    def test_filter_leaves_fewer_candidates(self) -> None:
        """40 % against 35 % is no decision, but with only one left it is."""
        a = make_path("a", {"title": text("tax")}, LEARNED)
        b = make_path("b", assignment=LEARNED)
        classifier = FakeClassifier({a: 0.35, b: 0.4, -1: 0.05})
        assert decide(DocumentFactory(title="tax"), classifier) is None
        assert decide(DocumentFactory(title="x"), classifier) == b

    def test_none_wins(self) -> None:
        a = make_path("a", assignment=LEARNED)
        assert decide(DocumentFactory(), FakeClassifier({a: 0.4, -1: 0.6})) is None

    @pytest.mark.parametrize("trained", [None, {-1: 1.0}])
    def test_not_trained(self, trained: dict | None) -> None:
        make_path("a", assignment=LEARNED)
        assert decide(DocumentFactory(), FakeClassifier(trained)) is None

    def test_stays_while_its_filter_matches(self) -> None:
        a = make_path("a", {"content": text("tax")}, LEARNED)
        b = make_path("b", assignment=LEARNED)
        classifier = FakeClassifier({a: 0.05, b: 0.9, -1: 0.05})
        document = DocumentFactory(content="tax")
        assert decide(document, classifier) == b
        assert decide(document, classifier, learned_before=a.pk) == a
        document.content = "other"
        assert decide(document, classifier, learned_before=a.pk) == b


class TestUpstreamFields:
    @pytest.mark.parametrize(
        ("algorithm", "match"),
        [
            (MatchingModel.MATCH_ANY, "invoice acme"),
            (MatchingModel.MATCH_ALL, "invoice acme"),
            (MatchingModel.MATCH_LITERAL, "invoice from"),
            (MatchingModel.MATCH_REGEX, r"inv\w+ from"),
            (MatchingModel.MATCH_FUZZY, "invoice form acme"),
            (MatchingModel.MATCH_ANY, ""),
            (MatchingModel.MATCH_ANY, "  "),
            (MatchingModel.MATCH_NONE, "invoice"),
        ],
    )
    @pytest.mark.parametrize("insensitive", [True, False])
    @pytest.mark.parametrize(
        "content",
        ["Invoice from ACME", "invoice from acme", "letter", "", "my_invoice"],
    )
    def test_same_result_as_before(
        self,
        algorithm: int,
        match: str,
        content: str,
        *,
        insensitive: bool,
    ) -> None:
        path = StoragePath.objects.create(
            name="a",
            path="a",
            match=match,
            matching_algorithm=algorithm,
            is_insensitive=insensitive,
        )
        document = DocumentFactory(content=content)
        assert (decide(document) is not None) == matches(path, document)

    @pytest.mark.parametrize(
        ("rule", "columns"),
        [
            (
                {"filter": {"content": text("x", MatchingModel.MATCH_ALL)}},
                (MatchingModel.MATCH_ALL, "x"),
            ),
            ({"assignment": LEARNED}, (MatchingModel.MATCH_AUTO, "")),
            (
                {"assignment": LEARNED, "filter": {"content": text("x")}},
                (MatchingModel.MATCH_AUTO, "x"),
            ),
            ({"filter": {"title": text("x")}}, (MatchingModel.MATCH_NONE, "")),
            ({"enabled": False}, (MatchingModel.MATCH_NONE, "")),
        ],
    )
    def test_saving_it_back_changes_nothing(
        self,
        rule: dict[str, Any],
        columns: tuple[int, str],
    ) -> None:
        path = make_path("a", **rule)
        assert (path.matching_algorithm, path.match) == columns
        before = StoragePathRule.objects.values().get()
        path.name = "renamed"
        path.save()
        assert StoragePathRule.objects.values().get() == before

    def test_changes_by_an_app(self) -> None:
        path = StoragePath.objects.create(
            name="a",
            path="a",
            matching_algorithm=MatchingModel.MATCH_NONE,
        )
        rule = path.assignment_rule  # type: ignore[attr-defined]
        assert not rule.enabled
        title = {"title": text("tax")}
        storage_rules.change(path, {"filter": title})

        path.refresh_from_db()
        path.matching_algorithm = MatchingModel.MATCH_AUTO
        path.save()
        rule.refresh_from_db()
        assert (rule.enabled, rule.assignment, rule.filter) == (True, LEARNED, title)

        path.matching_algorithm, path.match = MatchingModel.MATCH_ANY, "invoice"
        path.save()
        rule.refresh_from_db()
        assert rule.assignment == ALWAYS
        assert rule.filter == title | {"content": text("invoice")}

        path.match = "bill"
        path.save()
        rule.refresh_from_db()
        assert rule.filter == title | {"content": text("bill")}

        path.matching_algorithm = MatchingModel.MATCH_NONE
        path.save()
        rule.refresh_from_db()
        assert not rule.enabled

    def test_removed_text_never_matches_everything(self) -> None:
        path = StoragePath.objects.create(
            name="a",
            path="a",
            match="tax",
            matching_algorithm=MatchingModel.MATCH_ANY,
        )
        path.match = ""
        path.save()
        assert decide(DocumentFactory(content="tax")) is None


class TestPositions:
    def order(self) -> list[str]:
        return list(
            StoragePathRule.objects.values_list("storage_path__name", flat=True),
        )

    def test_new_path_is_above_the_catch_all(self) -> None:
        make_path("a", {"title": text("x")})
        rest = make_path("rest")
        assert storage_rules.unreachable() == set()
        make_path("b", {"title": text("y")})
        assert self.order() == ["a", "b", "rest"]
        storage_rules.reorder([rest.pk])
        assert self.order() == ["a", "b", "rest"]

    def test_unreachable(self) -> None:
        a = make_path("a", {"title": text("x")})
        b = make_path("b", assignment=LEARNED)
        make_path("off", enabled=False)
        rest = make_path("rest")
        storage_rules.reorder([rest.pk, a.pk, b.pk])
        assert storage_rules.unreachable() == {a.pk, b.pk}
        storage_rules.change(rest, {"assignment": LEARNED})
        assert storage_rules.unreachable() == set()

    def test_others_keep_their_place(self) -> None:
        a, b, c, d = (make_path(name, enabled=False) for name in "abcd")
        storage_rules.reorder([d.pk, b.pk, 99999])
        assert self.order() == ["a", "d", "c", "b"]
        storage_rules.reorder([c.pk, a.pk, b.pk, d.pk])
        assert self.order() == ["c", "a", "b", "d"]
