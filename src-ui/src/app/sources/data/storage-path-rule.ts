// Rules that assign storage paths automatically (#214, _fork/API.md).

import {
  MATCHING_ALGORITHMS,
  MATCH_ANY,
  MATCH_AUTO,
  MATCH_NONE,
} from 'src/app/data/matching-model'
import type { StoragePathTarget } from './storage-location'

export interface TextCondition {
  algorithm: number
  text: string
  insensitive: boolean
}

export interface ObjectCondition {
  match: 'any' | 'none' | 'empty'
  ids: number[]
}

export interface TagCondition {
  any?: number[]
  all?: number[]
  none?: number[]
}

export interface DateCondition {
  from?: string | null
  to?: string | null
}

/** All have to match; what is missing is not checked. */
export interface StoragePathFilter {
  content?: TextCondition
  title?: TextCondition
  filename?: TextCondition
  correspondents?: ObjectCondition
  document_types?: ObjectCondition
  owners?: ObjectCondition
  tags?: TagCondition
  created?: DateCondition
  /** JSON, as in saved views and workflows */
  custom_fields?: string
}

export type StoragePathAssignment = 'always' | 'learned'

export interface StoragePathRule {
  enabled: boolean
  /** The first rule that applies wins */
  position: number
  assignment: StoragePathAssignment
  filter: StoragePathFilter
}

export type StoragePathRuleChange = Partial<Omit<StoragePathRule, 'position'>>

export type ConditionKind =
  | 'content'
  | 'title'
  | 'filename'
  | 'correspondents'
  | 'document_types'
  | 'owners'
  | 'tags_any'
  | 'tags_all'
  | 'tags_none'
  | 'created'
  | 'custom_fields'

export const TEXT_KINDS: ConditionKind[] = ['content', 'title', 'filename']
export const OBJECT_KINDS: ConditionKind[] = [
  'correspondents',
  'document_types',
  'owners',
]
export const TAG_KINDS: ConditionKind[] = ['tags_any', 'tags_all', 'tags_none']

export const CONDITION_KINDS: { id: ConditionKind; label: string }[] = [
  {
    id: 'content',
    label: $localize`:@@sources.rule.content:Content`,
  },
  { id: 'title', label: $localize`:@@sources.rule.titleField:Title` },
  {
    id: 'filename',
    label: $localize`:@@sources.rule.filename:Original file name`,
  },
  {
    id: 'correspondents',
    label: $localize`:@@sources.rule.correspondent:Correspondent`,
  },
  {
    id: 'document_types',
    label: $localize`:@@sources.rule.documentType:Document type`,
  },
  { id: 'tags_any', label: $localize`:@@sources.rule.tagsAny:Has any tag` },
  { id: 'tags_all', label: $localize`:@@sources.rule.tagsAll:Has all tags` },
  {
    id: 'tags_none',
    label: $localize`:@@sources.rule.tagsNone:Does not have tags`,
  },
  { id: 'created', label: $localize`:@@sources.rule.created:Date created` },
  { id: 'owners', label: $localize`:@@sources.rule.owner:Owner` },
  {
    id: 'custom_fields',
    label: $localize`:@@sources.rule.customFields:Custom fields`,
  },
]

export const TEXT_ALGORITHMS = MATCHING_ALGORITHMS.filter(
  ({ id }) => id !== MATCH_AUTO && id !== MATCH_NONE
).map(({ id, shortName }) => ({ id, name: shortName }))

/** One line of the filter in the dialog. */
export interface Condition {
  kind: ConditionKind
  value: any
}

export function newCondition(kind: ConditionKind): Condition {
  if (TEXT_KINDS.includes(kind)) {
    return {
      kind,
      value: { algorithm: MATCH_ANY, text: '', insensitive: true },
    }
  }
  if (OBJECT_KINDS.includes(kind)) {
    return { kind, value: { match: 'any', ids: [] } }
  }
  if (TAG_KINDS.includes(kind)) return { kind, value: [] }
  return { kind, value: kind === 'created' ? {} : '' }
}

/** In the order of the menu. */
export function toConditions(filter: StoragePathFilter): Condition[] {
  return CONDITION_KINDS.map(({ id: kind }) => ({
    kind,
    value: kind.startsWith('tags_')
      ? filter.tags?.[kind.slice('tags_'.length)]
      : filter[kind],
  })).filter(({ value }) => value !== undefined)
}

export function toFilter(conditions: Condition[]): StoragePathFilter {
  const filter: StoragePathFilter = {}
  for (const { kind, value } of conditions) {
    if (kind.startsWith('tags_')) {
      filter.tags = { ...filter.tags, [kind.slice('tags_'.length)]: value }
    } else {
      filter[kind] = value
    }
  }
  return filter
}

/** Whether it would not be saved as it is, or widen the filter. */
export function isIncomplete({ kind, value }: Condition): boolean {
  if (TEXT_KINDS.includes(kind)) return !value.text.trim()
  if (OBJECT_KINDS.includes(kind)) {
    return value.match !== 'empty' && !value.ids?.length
  }
  if (TAG_KINDS.includes(kind)) return !value?.length
  if (kind === 'created') return !value.from && !value.to
  return !value
}

export function isCatchAll(rule: StoragePathRule): boolean {
  return (
    rule.enabled &&
    rule.assignment === 'always' &&
    !Object.keys(rule.filter).length
  )
}

/** Rules below one that matches every document, in the given order. */
export function unreachable(targets: StoragePathTarget[]): Set<number> {
  const enabled = targets.filter((target) => target.rule?.enabled)
  const first = enabled.findIndex((target) => isCatchAll(target.rule))
  return new Set(
    first < 0 ? [] : enabled.slice(first + 1).map((target) => target.id)
  )
}

export function inOrder(targets: StoragePathTarget[]): StoragePathTarget[] {
  return targets
    .filter((target) => target.rule)
    .sort((a, b) => a.rule.position - b.rule.position)
}

/** E.g. "Always: Title, Has any tag". */
export function ruleSummary(rule: StoragePathRule): string {
  if (!rule.enabled) return $localize`:@@sources.rule.off:Not automatically`
  const kind =
    rule.assignment === 'learned'
      ? $localize`:@@sources.rule.learned:Learned`
      : $localize`:@@sources.rule.always:Always`
  const labels = toConditions(rule.filter).map(
    (condition) => CONDITION_KINDS.find((k) => k.id === condition.kind).label
  )
  return labels.length ? `${kind}: ${labels.join(', ')}` : kind
}

// --- documents ---

/** Whether the storage path of a document follows the rules. */
export interface DocumentStoragePath {
  mode: 'automatic' | 'fixed'
  storage_path: number | null
  assigned_by: StoragePathAssignment | ''
  /** Has an inbox tag: nothing is assigned until it is removed */
  waiting: boolean
  /** What the rules decide on */
  result: number | null
  result_name: string
}

export interface StoragePathCheckChange {
  document: number
  title: string
  old_name: string | null
  new_name: string
  assigned_by: StoragePathAssignment
  waiting: boolean
}

export interface StoragePathCheckPlan {
  changes: StoragePathCheckChange[]
  /** Fixed documents that become automatic */
  set_automatic: number[]
  fixed: number
  unchanged: number
  not_permitted: number
}
