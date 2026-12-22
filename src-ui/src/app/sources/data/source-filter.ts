import type { FilterRuleType } from 'src/app/data/filter-rule-type'

/**
 * Saved-view filter rule types of the fork (#142, #169). They start at 1000 so they
 * never collide with upstream's numbers and match
 * `src/sources/filters.py` (SOURCES_RULE_TYPES).
 */
export const FILTER_SOURCE_DRIVE_ALL = 1000
export const FILTER_SOURCE_DRIVE_ANY = 1001
export const FILTER_SOURCE_DRIVE_NONE = 1002
export const FILTER_IS_INDEXED = 1003
export const FILTER_SOURCE_PATH = 1004

export const SOURCES_FILTER_RULE_TYPE_IDS = [
  FILTER_SOURCE_DRIVE_ALL,
  FILTER_SOURCE_DRIVE_ANY,
  FILTER_SOURCE_DRIVE_NONE,
  FILTER_IS_INDEXED,
  FILTER_SOURCE_PATH,
]

/** Appended to upstream's FILTER_RULE_TYPES (query params and saved views). */
export const SOURCES_FILTER_RULE_TYPES: FilterRuleType[] = [
  {
    id: FILTER_SOURCE_DRIVE_ALL,
    filtervar: 'source_drive__id__all',
    datatype: 'number',
    multi: true,
  },
  {
    id: FILTER_SOURCE_DRIVE_ANY,
    filtervar: 'source_drive__id__in',
    datatype: 'number',
    multi: true,
  },
  {
    id: FILTER_SOURCE_DRIVE_NONE,
    filtervar: 'source_drive__id__none',
    datatype: 'number',
    multi: true,
  },
  {
    id: FILTER_IS_INDEXED,
    filtervar: 'is_indexed',
    datatype: 'boolean',
    multi: false,
    default: true,
  },
  {
    id: FILTER_SOURCE_PATH,
    filtervar: 'source_path',
    datatype: 'string',
    multi: false,
  },
]

/** A drive offered by the source filter (GET /api/sources/filter-options/). */
export interface DriveFilterOption {
  id: number
  name: string
  short_name: string
  kind: string
  account_name: string
  document_count: number
}
