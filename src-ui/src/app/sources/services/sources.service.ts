import { HttpClient, HttpParams } from '@angular/common/http'
import { Injectable, inject } from '@angular/core'
import { Observable } from 'rxjs'
import { environment } from 'src/environments/environment'
import { DriveFilterOption } from '../data/source-filter'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import {
  AvailableDrive,
  DocumentSources,
  DriveTarget,
  DeletedFile,
  FileChange,
  FileChangeSelection,
  FileChangeSummary,
  FileDeletion,
  FileDeletionSummary,
  FilenameDatesPlan,
  FileOperation,
  FolderEntry,
  FoundPhoto,
  IgnoredItem,
  IgnoreFilesPlan,
  IndexedDocuments,
  Paginated,
  PathRule,
  PermissionsTarget,
  PhotoGroup,
  PhotoSearch,
  ProblemFile,
  ProblemGroup,
  ProblemSelection,
  RemovalSummary,
  RemovalTarget,
  RulePreview,
  RuleSpec,
  RuleTestResult,
  SourceAccount,
  SourceAdapterType,
  SourceDrive,
  SourcePermissions,
  SourcePermissionsUpdate,
  SourcesStatus,
  StorageMovePlan,
  StorageMoveResult,
} from '../data/sources'
import {
  StoragePathTarget,
  StoragePathTargetUpdate,
  StoragePathTargets,
} from '../data/storage-location'
import {
  DocumentStoragePath,
  StoragePathCheckPlan,
} from '../data/storage-path-rule'

/** Client of the fork's /api/sources/ endpoints. */
@Injectable({ providedIn: 'root' })
export class SourcesService {
  private readonly http = inject(HttpClient)

  private url(path: string): string {
    return `${environment.apiBaseUrl}sources/${path}`
  }

  // --- status and adapters ---

  status(): Observable<SourcesStatus> {
    return this.http.get<SourcesStatus>(this.url('status/'))
  }

  /** Drives for the document list's source filter, readable by every user. */
  filterOptions(): Observable<DriveFilterOption[]> {
    return this.http.get<DriveFilterOption[]>(this.url('filter-options/'))
  }

  adapters(): Observable<SourceAdapterType[]> {
    return this.http.get<SourceAdapterType[]>(this.url('adapters/'))
  }

  // --- accounts ---

  listAccounts(): Observable<SourceAccount[]> {
    return this.http.get<SourceAccount[]>(this.url('accounts/'))
  }

  createAccount(account: Partial<SourceAccount>): Observable<SourceAccount> {
    return this.http.post<SourceAccount>(this.url('accounts/'), account)
  }

  updateAccount(
    id: number,
    changes: Partial<SourceAccount>
  ): Observable<SourceAccount> {
    return this.http.patch<SourceAccount>(this.url(`accounts/${id}/`), changes)
  }

  connect(
    adapterType: string,
    kind: string | null,
    accountId: number | null = null
  ): Observable<{ authorize_url: string }> {
    return this.http.post<{ authorize_url: string }>(
      this.url('accounts/connect/'),
      { adapter_type: adapterType, kind, account: accountId }
    )
  }

  adminConsent(
    adapterType: string,
    tenant: string
  ): Observable<{ authorize_url: string }> {
    return this.http.post<{ authorize_url: string }>(
      this.url('accounts/admin-consent/'),
      { adapter_type: adapterType, tenant }
    )
  }

  availableDrives(
    accountId: number,
    search: string | null = null
  ): Observable<AvailableDrive[]> {
    let params = new HttpParams()
    if (search) params = params.set('search', search)
    return this.http.get<AvailableDrive[]>(
      this.url(`accounts/${accountId}/available-drives/`),
      { params }
    )
  }

  folders(
    accountId: number,
    driveExternalId: string,
    path: string = '/'
  ): Observable<FolderEntry[]> {
    const params = new HttpParams()
      .set('drive', driveExternalId)
      .set('path', path)
    return this.http.get<FolderEntry[]>(
      this.url(`accounts/${accountId}/folders/`),
      { params }
    )
  }

  // --- removing (drives and accounts) ---

  private removalUrl(target: RemovalTarget): string {
    return this.url(`${target.type}s/${target.id}/`)
  }

  /** How many documents removing the target affects. */
  removalSummary(target: RemovalTarget): Observable<RemovalSummary> {
    return this.http.get<RemovalSummary>(`${this.removalUrl(target)}removal/`)
  }

  /**
   * Removes the target. With ``deleteDocuments`` the documents that exist only
   * there go to the trash, and the removal continues in the background.
   */
  remove(target: RemovalTarget, deleteDocuments: boolean): Observable<unknown> {
    let params = new HttpParams()
    if (deleteDocuments) params = params.set('delete_documents', true)
    return this.http.delete(this.removalUrl(target), { params })
  }

  // --- owner and permissions (drives and accounts) ---

  private permissionsUrl(target: PermissionsTarget): string {
    return this.url(`${target.type}s/${target.id}/permissions/`)
  }

  getPermissions(target: PermissionsTarget): Observable<SourcePermissions> {
    return this.http.get<SourcePermissions>(this.permissionsUrl(target))
  }

  updatePermissions(
    target: PermissionsTarget,
    changes: SourcePermissionsUpdate
  ): Observable<SourcePermissions> {
    return this.http.patch<SourcePermissions>(
      this.permissionsUrl(target),
      changes
    )
  }

  // --- drives ---

  listDrives(): Observable<SourceDrive[]> {
    return this.http.get<SourceDrive[]>(this.url('drives/'))
  }

  getDrive(id: number): Observable<SourceDrive> {
    return this.http.get<SourceDrive>(this.url(`drives/${id}/`))
  }

  createDrive(drive: SourceDrive): Observable<SourceDrive> {
    return this.http.post<SourceDrive>(this.url('drives/'), drive)
  }

  updateDrive(
    id: number,
    changes: Partial<SourceDrive>
  ): Observable<SourceDrive> {
    return this.http.patch<SourceDrive>(this.url(`drives/${id}/`), changes)
  }

  syncDrive(id: number): Observable<{ task_id: string | null }> {
    return this.http.post<{ task_id: string | null }>(
      this.url(`drives/${id}/sync/`),
      {}
    )
  }

  /** Queues the drive's failed backlog files again. */
  retryFailed(id: number): Observable<{ queued: number }> {
    return this.http.post<{ queued: number }>(
      this.url(`drives/${id}/retry-failed/`),
      {}
    )
  }

  /** Failed files per cause. */
  problemGroups(id: number): Observable<ProblemGroup[]> {
    return this.http.get<ProblemGroup[]>(
      this.url(`drives/${id}/problems/summary/`)
    )
  }

  listProblems(
    id: number,
    cause: string,
    page: number,
    pageSize: number
  ): Observable<Paginated<ProblemFile>> {
    const params = new HttpParams()
      .set('cause', cause)
      .set('page', page)
      .set('page_size', pageSize)
    return this.http.get<Paginated<ProblemFile>>(
      this.url(`drives/${id}/problems/`),
      { params }
    )
  }

  retryProblems(
    id: number,
    selection: ProblemSelection
  ): Observable<{ queued: number }> {
    return this.http.post<{ queued: number }>(
      this.url(`drives/${id}/problems/retry/`),
      selection
    )
  }

  ignoreProblems(
    id: number,
    selection: ProblemSelection
  ): Observable<{ ignored: number }> {
    return this.http.post<{ ignored: number }>(
      this.url(`drives/${id}/problems/ignore/`),
      selection
    )
  }

  defaultRules(): Observable<RuleSpec[]> {
    return this.http.get<RuleSpec[]>(this.url('drives/default-rules/'))
  }

  // --- rules ---

  getRules(driveId: number): Observable<PathRule[]> {
    return this.http.get<PathRule[]>(this.url(`drives/${driveId}/rules/`))
  }

  replaceRules(driveId: number, rules: RuleSpec[]): Observable<PathRule[]> {
    return this.http.put<PathRule[]>(this.url(`drives/${driveId}/rules/`), {
      rules,
    })
  }

  /** Dry run of ``rules`` (or the stored rules if null) for a drive. */
  preview(
    target: DriveTarget,
    rules: RuleSpec[] | null,
    limit: number | null = null
  ): Observable<RulePreview> {
    const body: Record<string, unknown> = { rules }
    if (limit) body['limit'] = limit
    if (target.id) {
      return this.http.post<RulePreview>(
        this.url(`drives/${target.id}/rules/preview/`),
        body
      )
    }
    return this.http.post<RulePreview>(this.url('drives/preview/'), {
      ...body,
      account: target.account,
      kind: target.kind,
      external_id: target.external_id,
      root_path: target.root_path || '/',
      case_sensitive: !!target.case_sensitive,
    })
  }

  testPath(
    target: DriveTarget,
    path: string,
    rules: RuleSpec[] | null
  ): Observable<RuleTestResult> {
    const body: Record<string, unknown> = { path, rules }
    if (target.id) {
      body['drive'] = target.id
    } else {
      body['account'] = target.account
      body['external_id'] = target.external_id
      body['root_path'] = target.root_path || '/'
    }
    if (target.case_sensitive !== undefined) {
      body['case_sensitive'] = target.case_sensitive
    }
    return this.http.post<RuleTestResult>(this.url('rules/test/'), body)
  }

  // --- rules of the storage paths (#214) ---

  /** IDs of storage paths; the first rule that applies wins. */
  orderStoragePaths(storagePaths: number[]): Observable<void> {
    return this.http.post<void>(this.url('storage-paths/order/'), {
      storage_paths: storagePaths,
    })
  }

  documentStoragePath(documentId: number): Observable<DocumentStoragePath> {
    return this.http.get<DocumentStoragePath>(
      this.url(`documents/${documentId}/storage-path/`)
    )
  }

  setDocumentStoragePathMode(
    documentId: number,
    mode: DocumentStoragePath['mode']
  ): Observable<DocumentStoragePath> {
    return this.http.post<DocumentStoragePath>(
      this.url(`documents/${documentId}/storage-path/`),
      { mode }
    )
  }

  /** What checking the rules for these documents would do. */
  previewStoragePathChecks(
    selection: DocumentSelectionQuery,
    includeFixed: boolean
  ): Observable<StoragePathCheckPlan> {
    return this.http.post<StoragePathCheckPlan>(
      this.url('storage-path-checks/preview/'),
      { ...selection, include_fixed: includeFixed }
    )
  }

  checkStoragePaths(
    documents: number[],
    includeFixed: boolean
  ): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(this.url('storage-path-checks/'), {
      documents,
      include_fixed: includeFixed,
    })
  }

  // --- storage locations of storage paths ---

  storagePathTargets(): Observable<StoragePathTargets> {
    return this.http.get<StoragePathTargets>(this.url('storage-paths/'))
  }

  updateStoragePathTarget(
    id: number,
    changes: StoragePathTargetUpdate
  ): Observable<StoragePathTarget> {
    return this.http.patch<StoragePathTarget>(
      this.url(`storage-paths/${id}/`),
      changes
    )
  }

  // --- ignored files ---

  listIgnored(
    driveId: number,
    page: number = 1,
    pageSize: number = 50
  ): Observable<Paginated<IgnoredItem>> {
    const params = new HttpParams()
      .set('drive', driveId)
      .set('page', page)
      .set('page_size', pageSize)
    return this.http.get<Paginated<IgnoredItem>>(this.url('ignored/'), {
      params,
    })
  }

  ignore(item: {
    drive: number
    external_id: string
    path: string
  }): Observable<IgnoredItem> {
    return this.http.post<IgnoredItem>(this.url('ignored/'), item)
  }

  reinclude(id: number): Observable<void> {
    return this.http.delete<void>(this.url(`ignored/${id}/`))
  }

  // --- documents ---

  documentSources(documentId: number): Observable<DocumentSources> {
    return this.http.get<DocumentSources>(this.url(`documents/${documentId}/`))
  }

  /** Uploads, renames or moves the file of a document again now. */
  retryFileOperation(documentId: number): Observable<FileOperation | null> {
    return this.http.post<FileOperation | null>(
      this.url(`documents/${documentId}/file-operation/retry/`),
      {}
    )
  }

  /** Tries again to bring back the file of a restored document. */
  retryDeletedFile(documentId: number): Observable<DeletedFile | null> {
    return this.http.post<DeletedFile | null>(
      this.url(`documents/${documentId}/deleted-file/retry/`),
      {}
    )
  }

  // --- large changes of files (admins) ---

  fileChangeSummary(): Observable<FileChangeSummary> {
    return this.http.get<FileChangeSummary>(this.url('file-changes/summary/'))
  }

  listFileChanges(
    page: number,
    pageSize: number
  ): Observable<Paginated<FileChange>> {
    const params = new HttpParams().set('page', page).set('page_size', pageSize)
    return this.http.get<Paginated<FileChange>>(this.url('file-changes/'), {
      params,
    })
  }

  confirmFileChanges(
    selection: FileChangeSelection
  ): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(
      this.url('file-changes/confirm/'),
      selection
    )
  }

  rejectFileChanges(
    selection: FileChangeSelection
  ): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(
      this.url('file-changes/reject/'),
      selection
    )
  }

  fileDeletionSummary(): Observable<FileDeletionSummary> {
    return this.http.get<FileDeletionSummary>(
      this.url('file-deletions/summary/')
    )
  }

  listFileDeletions(
    status: 'confirm' | 'failed',
    page: number,
    pageSize: number
  ): Observable<Paginated<FileDeletion>> {
    const params = new HttpParams()
      .set('status', status)
      .set('page', page)
      .set('page_size', pageSize)
    return this.http.get<Paginated<FileDeletion>>(this.url('file-deletions/'), {
      params,
    })
  }

  decideFileDeletions(
    decision: 'confirm' | 'reject' | 'retry' | 'dismiss',
    selection: FileChangeSelection
  ): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(
      this.url(`file-deletions/${decision}/`),
      selection
    )
  }

  /** What moving the documents to their storage path would do. */
  previewStorageMoves(
    selection: DocumentSelectionQuery
  ): Observable<StorageMovePlan> {
    return this.http.post<StorageMovePlan>(
      this.url('storage-moves/preview/'),
      selection
    )
  }

  moveToStoragePath(documents: number[]): Observable<StorageMoveResult> {
    return this.http.post<StorageMoveResult>(this.url('storage-moves/'), {
      documents,
    })
  }

  /** Which creation dates differ from the file names. */
  previewFilenameDates(
    selection: DocumentSelectionQuery
  ): Observable<FilenameDatesPlan> {
    return this.http.post<FilenameDatesPlan>(
      this.url('filename-dates/preview/'),
      selection
    )
  }

  setFilenameDates(
    documents: number[],
    include_changed: boolean
  ): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(this.url('filename-dates/'), {
      documents,
      include_changed,
    })
  }

  /** What ignoring the files of these documents would do. */
  previewIgnoreFiles(
    selection: DocumentSelectionQuery
  ): Observable<IgnoreFilesPlan> {
    return this.http.post<IgnoreFilesPlan>(
      this.url('ignore-files/preview/'),
      selection
    )
  }

  /** Never touches the files; the documents go to the trash. */
  ignoreFiles(documents: number[]): Observable<{ count: number }> {
    return this.http.post<{ count: number }>(this.url('ignore-files/'), {
      documents,
    })
  }

  photoSearch(): Observable<PhotoSearch> {
    return this.http.get<PhotoSearch>(this.url('photos/search/'))
  }

  startPhotoSearch(): Observable<PhotoSearch> {
    return this.http.post<PhotoSearch>(this.url('photos/search/'), {})
  }

  stopPhotoSearch(): Observable<PhotoSearch> {
    return this.http.delete<PhotoSearch>(this.url('photos/search/'))
  }

  /** Suggested images; ``count`` may be larger than the list. */
  foundPhotos(
    group: PhotoGroup
  ): Observable<{ count: number; results: FoundPhoto[] }> {
    return this.http.get<{ count: number; results: FoundPhoto[] }>(
      this.url('photos/'),
      { params: { group } }
    )
  }

  /** ``ignore``: like ``ignoreFiles``; ``keep``: never suggested again. */
  decideOnPhotos(
    ignore: number[],
    keep: number[]
  ): Observable<{ ignored: number; kept: number }> {
    return this.http.post<{ ignored: number; kept: number }>(
      this.url('photos/'),
      { ignore, keep }
    )
  }

  indexedDocuments(documents: number[]): Observable<IndexedDocuments> {
    return this.http.post<IndexedDocuments>(this.url('documents/indexed/'), {
      documents,
    })
  }
}
