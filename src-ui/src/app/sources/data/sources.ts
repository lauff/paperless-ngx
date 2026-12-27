// Data models of the fork's /api/sources/ endpoints (see _fork/API.md).
import { SourceMode } from './storage-location'

export type RuleKind = 'include' | 'exclude'

export type DriveHealth =
  | 'ok'
  | 'error'
  | 'never'
  | 'inactive'
  | 'reauth_required'
  | 'offline'
  | 'removing'

export type AccountKind = 'personal' | 'business' | 'other'

export type AccountStatus = 'ok' | 'reauth_required' | 'error'

export interface SourceCapabilities {
  push_notifications: boolean
  stable_ids: boolean
  upload: boolean
  streaming: boolean
  preview: boolean
  interactive_auth: boolean
  /** What the source supports */
  modes?: SourceMode[]
  /** Set outside Paperless (Windows: on the PC) */
  external_mode?: boolean
  /** Deleted files go to a recycle bin of the source */
  recycle_bin?: boolean
  /** A trash folder can be set for deleted files */
  trash_folder?: boolean
}

export interface SourceAdapterType {
  type_key: string
  display_name: string
  capabilities: SourceCapabilities
}

export interface SourceAccount {
  id?: number
  adapter_type: string
  adapter_name?: string
  name: string
  kind: AccountKind
  tenant_id?: string
  username?: string
  status?: AccountStatus
  status_message?: string
  has_credentials?: boolean
  /** Being removed with its documents in the background */
  removing?: boolean
  drive_count?: number
  owner?: number | null
  owner_name?: string | null
  /** false: nothing is passed on to documents until saved once (#179) */
  permissions_confirmed?: boolean
}

export interface SyncState {
  last_run: string | null
  last_success: string | null
  last_error: string
  items_total: number
  last_counts: Record<string, number>
  warnings: string[]
}

/** Files of a drive waiting to be consumed (initial indexing, #35). */
export interface BacklogProgress {
  pending: number
  processing: number
  failed: number
  done_last_hour: number
  /** Estimate from the last hour's rate; null = no estimate yet */
  eta_seconds: number | null
  /** Nothing in progress because other sources use the slots */
  waiting?: boolean
  /** Seconds since the last finished file, only once an hour or more */
  stalled_seconds?: number | null
  /**
   * Waiting files (part of `pending`) that may have been moved from a source
   * that can't be reached right now, and the names of those sources
   */
  held?: number
  held_for?: string[]
}

/** Giving every file its own document, once after the update (#188). */
export interface SplitProgress {
  total: number
  done: number
  /** Documents that could not be split */
  skipped: number
  started_at: string
  finished_at: string | null
}

/** Failed files of a source with the same cause. */
export interface ProblemGroup {
  cause: string
  count: number
  /** How many of them can be ignored */
  ignorable: number
}

/** A file that could not be indexed. */
export interface ProblemFile {
  id: number
  path: string
  cause: string
  last_error: string
  attempts: number
  finished_at: string | null
  /** false: new version of a file that is already indexed */
  ignorable: boolean
}

/** Failed files an action applies to. */
export type ProblemSelection = { ids: number[] } | { cause: string }

export interface RuleSpec {
  kind: RuleKind
  expression: string
  comment?: string
}

export interface PathRule extends RuleSpec {
  id: number
  drive: number
  normalized: string
  position: number
}

export interface SourceDrive {
  id?: number
  account: number
  account_name?: string
  adapter_type?: string
  kind: string
  external_id: string
  root_path: string
  name: string
  short_name?: string
  web_url?: string
  active?: boolean
  /** What Paperless may do with the files (#187) */
  mode?: SourceMode
  /** The mode needs permissions the account does not have yet */
  mode_needs_sign_in?: boolean
  /** For deleted files, where there is no recycle bin; empty = off */
  trash_folder?: string
  case_sensitive?: boolean
  photo_heuristic?: boolean
  health?: DriveHealth
  sync_state?: SyncState | null
  rule_count?: number
  ignored_count?: number
  document_count?: number
  rules?: RuleSpec[] | null
  sync_task_id?: string | null
  backlog?: BacklogProgress
  /** Uses the owner and permissions of its account (#179) */
  inherit_permissions?: boolean
  /** Those that apply: the account's or its own */
  owner?: number | null
  owner_name?: string | null
  permissions_confirmed?: boolean
}

export interface DriveStatus {
  id: number
  name: string
  short_name: string
  kind: string
  active: boolean
  account: number
  account_name: string
  adapter_type: string
  health: DriveHealth
  sync_state: SyncState | null
  backlog?: BacklogProgress
}

export interface SourcesStatus {
  enabled: boolean
  /** The user owns an account or source, or is an admin */
  has_sources?: boolean
  drives: DriveStatus[]
  /** Admins only; null if there is nothing to report */
  splitting?: SplitProgress | null
}

/** Whose permissions are edited: an account (or Windows PC) or one source. */
export interface PermissionsTarget {
  type: 'drive' | 'account'
  id: number
  name: string
}

/** Users and groups, in the format of upstream's permissions form. */
export interface PermissionSet {
  view: { users: number[]; groups: number[] }
  change: { users: number[]; groups: number[] }
}

/** Owner and permissions of a source or account (#179). */
export interface SourcePermissions {
  owner: number | null
  permissions: PermissionSet
  /** Sources only */
  inherit?: boolean
  confirmed: boolean
  can_change_owner: boolean
  can_apply: boolean
  /** Existing documents that ``apply_to_documents`` would affect */
  documents: number
  documents_without_owner: number
}

export interface SourcePermissionsUpdate {
  owner?: number | null
  set_permissions?: PermissionSet
  inherit?: boolean
  apply_to_documents?: boolean
}

/** What is removed: one source, or an account with all its sources. */
export interface RemovalTarget {
  type: 'drive' | 'account'
  id: number
  name: string
}

/** Documents affected by a removal (#163). */
export interface RemovalSummary {
  documents_only_here: number
  documents_stored: number
  can_delete_documents: boolean
  /** Names of storage paths whose storage location is removed */
  storage_paths?: string[]
}

export interface AvailableDrive {
  external_id: string
  name: string
  kind: string
  web_url: string
  site_name: string
}

export interface FolderEntry {
  name: string
  path: string
}

/** Identifies a drive for previews: a saved one (id) or an unsaved one. */
export interface DriveTarget {
  id?: number
  account?: number
  kind?: string
  external_id?: string
  root_path?: string
  case_sensitive?: boolean
}

export interface PreviewSample {
  path: string
  rule: number | null
}

export interface RulePreview {
  total: number
  included: number
  excluded: number
  not_included: number
  truncated: boolean
  limit: number
  included_samples: string[]
  excluded_samples: PreviewSample[]
  rule_counts: number[]
  /** The first sync is still running; only the files found so far count. */
  partial?: boolean
}

export interface RuleTestResult {
  path: string
  included: boolean
  rule: number | null
  kind: RuleKind | null
  expression: string | null
}

export interface IgnoredItem {
  id: number
  drive: number
  drive_name: string
  external_id: string
  path: string
  reason: 'manual' | 'heuristic' | 'deleted'
  created: string
}

export interface DocumentLocation {
  id: number
  drive: number
  external_id: string
  drive_name: string
  drive_short_name: string
  drive_active: boolean
  account_name: string
  adapter_type: string
  path: string
  file_name: string
  status: 'present' | 'deleted' | 'unreachable' | 'pending_upload'
  size: number | null
  modified: string | null
  last_seen: string | null
  web_url: string | null
  preferred: boolean
}

export type FileOperationStatus =
  | 'idle'
  | 'waiting'
  | 'collected'
  | 'confirm'
  | 'queued'
  | 'running'
  | 'done'
  | 'failed'
  | 'refused'

/** ``transfer``: into another source, ``store``: from a source into Paperless */
export type FileOperationKind = 'upload' | 'move' | 'transfer' | 'store'

/** What happens to the file of a document (see _fork/FILE_OPERATIONS.md) */
export interface FileOperation {
  status: FileOperationStatus
  kind: FileOperationKind
  cause: 'change' | 'indexing'
  /**
   * /<drive short name>/<path>, or the path in the storage of Paperless with the
   * kind ``store``: preview while waiting, the real one afterwards
   */
  target: string | null
  drive: number | null
  drive_name: string | null
  error: string
  attempts: number
  finished_at: string | null
  can_retry: boolean
}

/** A planned change of a file that an admin can confirm or reject */
export interface FileChange {
  document: number
  title: string
  kind: FileOperationKind
  cause: 'change' | 'indexing'
  status: FileOperationStatus
  drive: number | null
  drive_name: string | null
  /** The source the file is in; null for an upload */
  old_drive_name: string | null
  /** Empty for an upload */
  old_path: string
  new_path: string
  /** Path of the same file in the target folder: only that one is kept */
  identical_file: string | null
}

export interface FileChangeSummary {
  waiting: number
  /** Found so far while sources are being indexed */
  collected: number
  merges: number
  limit: number
}

/** What deleting a document does with its file in a source (#194) */
export type DeleteOutcome = 'keep' | 'recycle_bin' | 'trash_folder' | 'gone'

export type DeletedFileStatus =
  'collected' | 'confirm' | 'queued' | 'running' | 'done' | 'failed'

export type DeletedFilePlace =
  'source' | 'recycle_bin' | 'trash_folder' | 'gone'

/** The file of a restored document that is not back yet */
export interface DeletedFile {
  status: DeletedFileStatus
  place: DeletedFilePlace
  path: string
  error: string
  can_retry: boolean
}

/** The file of a deleted document that waits for an admin */
export interface FileDeletion {
  document: number
  title: string
  drive: number
  drive_name: string
  path: string
  status: DeletedFileStatus
  place: DeletedFilePlace
  wanted: 'deleted' | 'restored' | 'purged'
  removes_to: DeleteOutcome
  error: string
  created: string
}

export interface FileDeletionSummary {
  waiting: number
  failed: number
  limit: number
}

/** A file that "Move to storage path" would move (#195) */
export interface PlannedMove {
  document: number
  title: string
  kind: FileOperationKind
  /** null: into the storage of Paperless */
  drive_name: string | null
  /** null: from the storage of Paperless */
  old_drive_name: string | null
  old_path: string
  new_path: string
  /** Has an inbox tag, moves when that is removed */
  waiting: boolean
  /** Path of the same file in the target folder: only that one is kept */
  identical_file: string | null
}

export interface UnmovableFile {
  document: number
  title: string
  path: string
  reason: string
}

export interface StorageMovePlan {
  moves: PlannedMove[]
  refused: UnmovableFile[]
  /** Files that are at the place of their storage path already */
  in_place: number
  needs_confirmation: boolean
}

export interface StorageMoveResult {
  count: number
  needs_confirmation: boolean
}

/** A creation date that would be taken from the file name (#212) */
export interface FilenameDate {
  document: number
  title: string
  file_name: string
  old_date: string
  new_date: string
  /** Changed after the document was added: only replaced on request */
  changed_later: boolean
  /** Where the file in a source goes because of the date; null: it stays */
  new_path: string | null
}

export interface FilenameDatesPlan {
  changes: FilenameDate[]
  not_permitted: number
  /** Documents that have the date of their file name already */
  correct: number
  without_date: number
  /** false: without the audit log, changed_later is always false */
  history_known: boolean
  starts_workflows: boolean
  /** More moved files than this need a confirmation; 0: none do */
  limit: number
}

/** What ignoring the files of selected documents means (#216) */
export interface IgnoreFilesPlan {
  /** They go to the trash, their files are ignored */
  documents: number[]
  not_in_source: number
  /** Being moved or read right now */
  busy: number
  not_permitted: number
  /** Until the trash is emptied */
  trash_days: number
}

/** Photo without text; photo with text; image without camera data and text */
export type PhotoGroup = 'photo' | 'text' | 'other'

/** The search for photos among the indexed images (#217) */
export interface PhotoSearch {
  running: boolean
  checked: number
  remaining: number
  failed: number
  /** Names of the sources that can't be reached right now */
  waiting: string[]
  started_at: string | null
  finished_at: string | null
  found: Record<PhotoGroup, number>
}

export interface FoundPhoto {
  document: number
  title: string
  drive_name: string
  path: string
  words: number
}

export type FileChangeSelection = { documents: number[] } | { all: true }

export interface DocumentSources {
  document: number
  external: boolean
  /** Original only in a source: file operations are blocked (#51) */
  indexed: boolean
  /** bulk_edit methods the backend rejects for this document */
  blocked_operations: string[]
  locations: DocumentLocation[]
  /** null if nothing is planned and nothing happened yet */
  file_operation: FileOperation | null
  /** Only if the file is not where it belongs after restoring the document */
  deleted_file?: DeletedFile | null
  on_delete?: DeleteOutcome
}

export interface IndexedDocuments {
  /** The requested documents whose original lives only in a source */
  indexed: number[]
  blocked_operations: string[]
  /** Those whose file is deleted together with them */
  deleted_with_file?: number[]
  /** Of these, those that go to no recycle bin or trash folder */
  deleted_for_good?: number[]
  /** Whether there is any source that deletes files with their documents */
  sources_delete_files?: boolean
  /** Whether "Move to storage path" can have any effect */
  can_move_files?: boolean
  /** There are sources, so "Ignore files" makes sense */
  can_ignore_files?: boolean
}

export interface Paginated<T> {
  count: number
  next: string | null
  previous: string | null
  results: T[]
}

/** Per-rule validation errors as returned by the API (one entry per rule). */
export type RuleErrors = Array<{ expression?: string[]; kind?: string[] }>

/** The form source names are compared in: trimmed, case-insensitive (#146). */
export function nameKey(name: string): string {
  return (name ?? '').trim().toLocaleLowerCase()
}

export function duplicateNameMessage(): string {
  return $localize`:@@sources.page.nameTaken:A source with this name already exists.`
}

/** The message for the server's errors on the ``name`` field. */
export function nameErrorMessage(errors: string | string[]): string {
  const messages = ([] as string[]).concat(errors)
  return messages.some((m) => /already exists/i.test(m))
    ? duplicateNameMessage()
    : messages.join(' ')
}

/**
 * How an account is labelled (#151): by its sign-in name (email/UPN), which is
 * unique, rather than by the display name, which two accounts of one person
 * share. Windows PCs and accounts without a sign-in name keep their name.
 */
export function accountLabel(
  account: Pick<SourceAccount, 'adapter_type' | 'name' | 'username'>
): string {
  if (account.adapter_type === 'windows_agent') return account.name
  return account.username?.trim() || account.name
}

/** The display name, when the label does not show it already. */
export function accountSecondaryName(
  account: Pick<SourceAccount, 'adapter_type' | 'name' | 'username'>
): string | null {
  const label = accountLabel(account)
  return account.name && account.name !== label ? account.name : null
}
