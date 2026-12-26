"""REST API of the rules of the storage paths (#214): filter, order, assignment.

See :mod:`sources.storage_rules` for what they mean and ``_fork/API.md`` for the
endpoints.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from documents.filters import CustomFieldQueryParser
from documents.models import MatchingModel
from documents.regex import validate_regex_pattern
from documents.serialisers import DocumentSelectionSerializer
from sources import storage_rules
from sources.models import StoragePathRule

if TYPE_CHECKING:
    from sources.storage_assignment import Change
    from sources.storage_assignment import Preview


class TextConditionSerializer(serializers.Serializer):
    algorithm = serializers.ChoiceField(
        choices=[
            choice
            for choice in MatchingModel.MATCHING_ALGORITHMS
            if choice[0] in storage_rules.TEXT_ALGORITHMS
        ],
        help_text="As matching_algorithm of a storage path.",
    )
    text = serializers.CharField(max_length=256, trim_whitespace=False)
    insensitive = serializers.BooleanField(default=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["algorithm"] == MatchingModel.MATCH_REGEX:
            try:
                validate_regex_pattern(attrs["text"])
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"text": _("Invalid regular expression.")},
                ) from exc
        return attrs


class ObjectConditionSerializer(serializers.Serializer):
    match = serializers.ChoiceField(
        choices=[
            ("any", _("is one of")),
            ("none", _("is none of")),
            ("empty", _("is not set")),
        ],
    )
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        default=list,
        help_text="IDs that do not exist any more match nothing.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["match"] == "empty":
            attrs["ids"] = []
        elif not attrs["ids"]:
            raise serializers.ValidationError({"ids": _("Select at least one.")})
        return attrs


class TagConditionSerializer(serializers.Serializer):
    """Several of them have to match all."""

    any = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=False,
    )
    all = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=False,
    )
    none = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=False,
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs:
            raise serializers.ValidationError({"any": _("Select at least one.")})
        return attrs


class DateConditionSerializer(serializers.Serializer):
    def get_fields(self) -> dict[str, serializers.Field]:
        # "from" is no name for a class attribute
        return {
            "from": serializers.DateField(required=False, allow_null=True),
            "to": serializers.DateField(required=False, allow_null=True),
        }

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        first, last = attrs.get("from"), attrs.get("to")
        if first and last and first > last:
            raise serializers.ValidationError(
                {"to": _("Must not be before the start.")},
            )
        if not first and not last:
            raise serializers.ValidationError({"from": _("Enter a date.")})
        return {key: value.isoformat() for key, value in attrs.items() if value}


class StoragePathFilterSerializer(serializers.Serializer):
    """All conditions have to match; those that are left out are not checked.

    Incomplete ones are errors: without them the filter would match more.
    """

    content = TextConditionSerializer(required=False, allow_null=True)
    title = TextConditionSerializer(required=False, allow_null=True)
    filename = TextConditionSerializer(
        required=False,
        allow_null=True,
        help_text="The file name when the document was added.",
    )
    correspondents = ObjectConditionSerializer(required=False, allow_null=True)
    document_types = ObjectConditionSerializer(required=False, allow_null=True)
    owners = ObjectConditionSerializer(required=False, allow_null=True)
    tags = TagConditionSerializer(required=False, allow_null=True)
    created = DateConditionSerializer(required=False, allow_null=True)
    custom_fields = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="JSON, as custom_field_query on /api/documents/.",
    )

    def validate_custom_fields(self, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise serializers.ValidationError(_("Complete the condition."))
        CustomFieldQueryParser("custom_fields").parse(value)
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # Stored as JSON, so without the types of DRF
        return {
            name: value
            for name, value in json.loads(json.dumps(attrs)).items()
            if value is not None
        }


class StoragePathRuleSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(
        required=False,
        help_text="false: only assigned by hand or by a workflow.",
    )
    position = serializers.IntegerField(
        read_only=True,
        help_text="The first rule that applies wins, see storage-paths/order/.",
    )
    assignment = serializers.ChoiceField(
        choices=StoragePathRule.Assignment.choices,
        required=False,
    )
    filter = StoragePathFilterSerializer(required=False)

    def to_representation(self, rule: StoragePathRule) -> dict[str, Any]:
        return {
            "enabled": rule.enabled,
            "position": rule.position,
            "assignment": rule.assignment,
            "filter": rule.filter,
        }


class StoragePathOrderSerializer(serializers.Serializer):
    storage_paths = serializers.ListField(
        child=serializers.IntegerField(),
        allow_empty=False,
        help_text="IDs in the order in which their rules are to be checked. Rules "
        "that are left out keep their place.",
    )


class DocumentStoragePathSerializer(serializers.Serializer):
    """Whether the storage path of a document follows the rules."""

    mode = serializers.ChoiceField(
        choices=[("automatic", _("Automatic")), ("fixed", _("Fixed"))],
        help_text="POST automatic: the rules decide again. POST fixed: keep the "
        "storage path the document has.",
    )
    storage_path = serializers.IntegerField(read_only=True, allow_null=True)
    assigned_by = serializers.ChoiceField(
        choices=[("", ""), *StoragePathRule.Assignment.choices],
        read_only=True,
        help_text="The kind of rule that assigned the storage path; empty if none.",
    )
    waiting = serializers.BooleanField(
        read_only=True,
        help_text="Has an inbox tag: the rules assign nothing until it is removed.",
    )
    result = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="The storage path the rules decide on; null if none applies, or "
        "for a fixed document.",
    )
    result_name = serializers.CharField(read_only=True)

    def to_representation(self, preview: Preview) -> dict[str, Any]:
        path = preview.storage_path
        rule = preview.rule
        return {
            "mode": "automatic" if preview.automatic else "fixed",
            "storage_path": path.pk if path else None,
            "assigned_by": preview.assigned_by,
            "waiting": preview.waiting,
            "result": rule.storage_path_id if rule else None,
            "result_name": rule.storage_path.name if rule else "",
        }


class StoragePathCheckRequestSerializer(DocumentSelectionSerializer):
    include_fixed = serializers.BooleanField(
        default=False,
        help_text="Set fixed documents back to automatic.",
    )


class StoragePathCheckChangeSerializer(serializers.Serializer):
    document = serializers.IntegerField(source="document.pk")
    title = serializers.CharField(source="document.title")
    old_name = serializers.CharField(
        allow_null=True,
        help_text="The current storage path; null if the document has none.",
    )
    new_name = serializers.CharField(source="rule.storage_path.name")
    assigned_by = serializers.ChoiceField(
        choices=StoragePathRule.Assignment.choices,
        source="rule.assignment",
    )
    waiting = serializers.BooleanField(
        help_text="Has an inbox tag: assigned when that is removed.",
    )

    def to_representation(self, change: Change) -> dict[str, Any]:
        path = change.document.storage_path
        return {
            "document": change.document.pk,
            "title": change.document.title,
            "old_name": path.name if path else None,
            "new_name": change.rule.storage_path.name,
            "assigned_by": change.rule.assignment,
            "waiting": change.waiting,
        }


class StoragePathCheckPlanSerializer(serializers.Serializer):
    changes = StoragePathCheckChangeSerializer(many=True)
    set_automatic = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="Fixed documents that become automatic.",
    )
    fixed = serializers.IntegerField(
        help_text="Fixed documents that are left alone.",
    )
    unchanged = serializers.IntegerField()
    not_permitted = serializers.IntegerField(
        help_text="Documents that the user may not change.",
    )


class StoragePathCheckResultSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        help_text="Documents that are looked at in the background.",
    )
