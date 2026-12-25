import {
  WorkflowTrigger,
  WorkflowTriggerType,
} from 'src/app/data/workflow-trigger'

/** "Tag Assigned" and "Tag Removed", as in `src/sources/tag_triggers.py`. */
export const TAG_TRIGGER_TYPES = [
  WorkflowTriggerType.TagAssigned,
  WorkflowTriggerType.TagRemoved,
]

export const TAG_TRIGGER_TYPE_OPTIONS = [
  {
    id: WorkflowTriggerType.TagAssigned,
    name: $localize`:@@sources.workflow.tagAssigned:Tag Assigned`,
  },
  {
    id: WorkflowTriggerType.TagRemoved,
    name: $localize`:@@sources.workflow.tagRemoved:Tag Removed`,
  },
]

export function isTagTrigger(type: WorkflowTriggerType): boolean {
  return TAG_TRIGGER_TYPES.includes(type)
}

/** The API refuses the tags for other types; their form does not show them. */
export function withoutUnsupportedTriggerTags(trigger: WorkflowTrigger) {
  if (!isTagTrigger(trigger.type)) {
    trigger.trigger_tags = []
  }
}
