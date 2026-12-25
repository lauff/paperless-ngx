import {
  WorkflowTrigger,
  WorkflowTriggerType,
} from 'src/app/data/workflow-trigger'
import { TAG_TRIGGER_TYPES } from './workflow-tag-trigger'

/** Triggers that can be limited to sources, as in `src/sources/workflows.py`. */
const TRIGGER_TYPES = [
  WorkflowTriggerType.Consumption,
  WorkflowTriggerType.DocumentAdded,
  WorkflowTriggerType.DocumentUpdated,
  ...TAG_TRIGGER_TYPES,
]

export function supportsSourceFilter(type: WorkflowTriggerType): boolean {
  return TRIGGER_TYPES.includes(type)
}

/** The API refuses the filter for other types; their form does not show it. */
export function withoutUnsupportedSourceFilter(trigger: WorkflowTrigger) {
  if (!supportsSourceFilter(trigger.type)) {
    trigger.filter_source_drives = null
    trigger.filter_source_path = null
  }
}
