import type {
  StoragePathRule,
  StoragePathRuleChange,
} from './storage-path-rule'

// Modes of sources and storage locations of storage paths (#187, _fork/API.md).

/** What Paperless may do with the files; each includes the ones before. */
export type SourceMode =
  'read_only' | 'upload_only' | 'move_rename' | 'move_rename_delete'

/** Suggested when a trash folder is switched on (as on the server). */
export const DEFAULT_TRASH_FOLDER = '/.paperless-trash'

export function modeLabel(mode: SourceMode | undefined): string {
  switch (mode) {
    case 'upload_only':
      return $localize`:@@sources.mode.uploadOnly:Upload Only`
    case 'move_rename':
      return $localize`:@@sources.mode.moveRename:Move-Rename`
    case 'move_rename_delete':
      return $localize`:@@sources.mode.moveRenameDelete:Move-Rename-Delete`
    default:
      return $localize`:@@sources.mode.readOnly:Read Only`
  }
}

/** Where the files of a storage path go. */
export type StorageLocation = 'current' | 'source' | 'paperless'

/** Starting with a short name before the update: converted, or to be checked. */
export type StoragePathReview = '' | 'converted' | 'candidate'

export interface StoragePathTarget {
  id: number
  name: string
  path: string
  location: StorageLocation
  drive: number | null
  /** Also the name of a source that was removed */
  drive_name: string
  source_removed: boolean
  review: StoragePathReview
  original_path: string
  /** Candidates only: what converting would set */
  suggested_drive: number | null
  suggested_path: string
  /** When it is assigned automatically (#214) */
  rule?: StoragePathRule
}

/** A source the user may select as storage location. */
export interface StorageLocationOption {
  id: number
  name: string
  mode: SourceMode
}

export interface StoragePathTargets {
  storage_paths: StoragePathTarget[]
  drives: StorageLocationOption[]
}

export interface StorageLocationChange {
  location: StorageLocation
  drive: number | null
}

export type StoragePathTargetUpdate = Partial<
  StorageLocationChange & { path: string; rule: StoragePathRuleChange }
>

export function locationLabel(target: StoragePathTarget | undefined): string {
  switch (target?.location) {
    case 'source':
      return target.source_removed
        ? $localize`:@@sources.location.removed:${target.drive_name}:name: (removed)`
        : target.drive_name
    case 'paperless':
      return 'Paperless'
    default:
      return $localize`:@@sources.location.current:Current location`
  }
}
