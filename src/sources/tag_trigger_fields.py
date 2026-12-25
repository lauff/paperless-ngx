"""REST API of the triggers "Tag Assigned" and "Tag Removed" (#207).

:class:`TagTriggerFields` is a base class of upstream's
``WorkflowTriggerSerializer``. It adds the two types to ``type`` and the field
``trigger_tags``, which is stored in :class:`sources.models.TagTrigger`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from documents.models import Tag
from sources.models import TagTrigger
from sources.tag_triggers import TAG_TRIGGER_TYPES
from sources.tag_triggers import add_trigger_types

if TYPE_CHECKING:
    from collections.abc import Iterable

    from documents.models import WorkflowTrigger

FIELD = "trigger_tags"


class _TriggerTagsField(serializers.ManyRelatedField):
    def get_attribute(self, instance: WorkflowTrigger) -> Iterable[Tag]:
        stored = getattr(instance, "tag_trigger", None)
        return stored.tags.all() if stored is not None else []


class TagTriggerFields(serializers.Serializer):
    trigger_tags = _TriggerTagsField(
        child_relation=serializers.PrimaryKeyRelatedField(queryset=Tag.objects.all()),
        required=False,
        help_text=_(
            "Tags whose assignment or removal starts the workflow, only for the "
            "types 1001 (Tag Assigned) and 1002 (Tag Removed).",
        ),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        add_trigger_types(self.fields["type"])

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs = super().validate(attrs)
        tags = attrs.get(FIELD)
        trigger_type = attrs.get("type", getattr(self.instance, "type", None))
        if trigger_type not in TAG_TRIGGER_TYPES:
            if tags:
                raise serializers.ValidationError(
                    {FIELD: _("Only for the types Tag Assigned and Tag Removed.")},
                )
        elif not tags and not self._keeps_stored_tags(attrs):
            raise serializers.ValidationError(
                {FIELD: _("Select at least one tag.")},
            )
        return attrs

    def _keeps_stored_tags(self, attrs: dict[str, Any]) -> bool:
        """A client may leave the field out, and a workflow whose tags were
        deleted can still be saved, e.g. to disable it."""
        # Nested in a workflow there is no instance, only the ID
        pk = getattr(self.instance, "pk", None) or attrs.get("id")
        stored = TagTrigger.objects.filter(trigger_id=pk).first() if pk else None
        if stored is None:
            return False
        return stored.tags.exists() == (FIELD not in attrs)

    def create(self, validated_data: dict[str, Any]) -> WorkflowTrigger:
        tags = validated_data.pop(FIELD, None)
        instance = super().create(validated_data)
        save_trigger_tags(instance, tags)
        return instance

    def update(
        self,
        instance: WorkflowTrigger,
        validated_data: dict[str, Any],
    ) -> WorkflowTrigger:
        tags = validated_data.pop(FIELD, None)
        instance = super().update(instance, validated_data)
        save_trigger_tags(instance, tags)
        return instance


def save_trigger_tags(trigger: WorkflowTrigger, tags: Iterable[Tag] | None) -> None:
    """Store the tags; ``None`` leaves them as they are."""
    if trigger.type not in TAG_TRIGGER_TYPES:
        TagTrigger.objects.filter(trigger=trigger).delete()
    elif tags is not None:
        stored, _created = TagTrigger.objects.get_or_create(trigger=trigger)
        stored.tags.set(tags)
    # Drop what an earlier read cached, the response is built from this instance
    trigger._state.fields_cache.pop("tag_trigger", None)
