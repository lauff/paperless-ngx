import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing'
import { TestBed } from '@angular/core/testing'
import { environment } from 'src/environments/environment'
import { SourcesService } from './sources.service'

const base = `${environment.apiBaseUrl}sources/`

describe('SourcesService', () => {
  let service: SourcesService
  let http: HttpTestingController

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    http = TestBed.inject(HttpTestingController)
  })

  afterEach(() => http.verify())

  it('reads status, adapters, accounts and drives', () => {
    service.status().subscribe()
    http.expectOne(`${base}status/`).flush({ enabled: true, drives: [] })
    service.adapters().subscribe()
    http.expectOne(`${base}adapters/`).flush([])
    service.filterOptions().subscribe()
    http.expectOne(`${base}filter-options/`).flush([])
    service.listAccounts().subscribe()
    http.expectOne(`${base}accounts/`).flush([])
    service.listDrives().subscribe()
    http.expectOne(`${base}drives/`).flush([])
    service.defaultRules().subscribe()
    http.expectOne(`${base}drives/default-rules/`).flush([])
  })

  it('manages accounts', () => {
    service
      .createAccount({ adapter_type: 'local', name: 'Server', kind: 'other' })
      .subscribe()
    let req = http.expectOne(`${base}accounts/`)
    expect(req.request.method).toBe('POST')
    expect(req.request.body.adapter_type).toBe('local')
    req.flush({})
    service.updateAccount(3, { name: 'X' }).subscribe()
    req = http.expectOne(`${base}accounts/3/`)
    expect(req.request.method).toBe('PATCH')
    req.flush({})
  })

  it('removes drives and accounts, with their documents on request', () => {
    const drive = { type: 'drive' as const, id: 4, name: 'Docs' }
    const account = { type: 'account' as const, id: 3, name: 'Server' }
    service.removalSummary(account).subscribe()
    expect(http.expectOne(`${base}accounts/3/removal/`).request.method).toBe(
      'GET'
    )
    service.remove(drive, false).subscribe()
    expect(http.expectOne(`${base}drives/4/`).request.method).toBe('DELETE')
    service.remove(account, true).subscribe()
    expect(
      http.expectOne(`${base}accounts/3/?delete_documents=true`).request.method
    ).toBe('DELETE')
  })

  it('starts sign-ins and admin consent', () => {
    service.connect('onedrive', 'business', 7).subscribe()
    let req = http.expectOne(`${base}accounts/connect/`)
    expect(req.request.body).toEqual({
      adapter_type: 'onedrive',
      kind: 'business',
      account: 7,
    })
    req.flush({ authorize_url: 'x' })
    service.adminConsent('onedrive', 'contoso').subscribe()
    req = http.expectOne(`${base}accounts/admin-consent/`)
    expect(req.request.body).toEqual({
      adapter_type: 'onedrive',
      tenant: 'contoso',
    })
    req.flush({ authorize_url: 'y' })
  })

  it('discovers drives and folders', () => {
    service.availableDrives(2, 'team').subscribe()
    http.expectOne(`${base}accounts/2/available-drives/?search=team`).flush([])
    service.availableDrives(2).subscribe()
    http.expectOne(`${base}accounts/2/available-drives/`).flush([])
    service.folders(2, 'b!1', '/Finance').subscribe()
    http
      .expectOne(`${base}accounts/2/folders/?drive=b!1&path=/Finance`)
      .flush([])
  })

  it('reads and changes storage locations', () => {
    service.storagePathTargets().subscribe()
    expect(http.expectOne(`${base}storage-paths/`).request.method).toBe('GET')
    service
      .updateStoragePathTarget(5, { location: 'source', drive: 4 })
      .subscribe()
    const req = http.expectOne(`${base}storage-paths/5/`)
    expect(req.request.method).toBe('PATCH')
    expect(req.request.body).toEqual({ location: 'source', drive: 4 })
  })

  it('manages drives', () => {
    service
      .createDrive({
        account: 1,
        kind: 'local',
        external_id: '/x',
        root_path: '/',
        name: 'X',
      })
      .subscribe()
    expect(http.expectOne(`${base}drives/`).request.method).toBe('POST')
    service.updateDrive(4, { active: false }).subscribe()
    expect(http.expectOne(`${base}drives/4/`).request.body).toEqual({
      active: false,
    })
    service.syncDrive(4).subscribe()
    expect(http.expectOne(`${base}drives/4/sync/`).request.method).toBe('POST')
    service.retryFailed(4).subscribe()
    expect(http.expectOne(`${base}drives/4/retry-failed/`).request.method).toBe(
      'POST'
    )
  })

  it('lists, retries and ignores problems', () => {
    service.problemGroups(4).subscribe()
    http.expectOne(`${base}drives/4/problems/summary/`).flush([])
    service.listProblems(4, 'damaged', 2, 25).subscribe()
    http.expectOne(
      `${base}drives/4/problems/?cause=damaged&page=2&page_size=25`
    )
    service.retryProblems(4, { ids: [7] }).subscribe()
    const retry = http.expectOne(`${base}drives/4/problems/retry/`)
    expect(retry.request.method).toBe('POST')
    expect(retry.request.body).toEqual({ ids: [7] })
    service.ignoreProblems(4, { cause: 'damaged' }).subscribe()
    const ignore = http.expectOne(`${base}drives/4/problems/ignore/`)
    expect(ignore.request.method).toBe('POST')
    expect(ignore.request.body).toEqual({ cause: 'damaged' })
  })

  it('reads and replaces rules', () => {
    service.getRules(4).subscribe()
    http.expectOne(`${base}drives/4/rules/`).flush([])
    service
      .replaceRules(4, [{ kind: 'include', expression: '*.pdf' }])
      .subscribe()
    const req = http.expectOne(`${base}drives/4/rules/`)
    expect(req.request.method).toBe('PUT')
    expect(req.request.body.rules[0].expression).toBe('*.pdf')
    req.flush([])
  })

  it('previews saved and unsaved drives', () => {
    service.preview({ id: 4 }, null).subscribe()
    let req = http.expectOne(`${base}drives/4/rules/preview/`)
    expect(req.request.body).toEqual({ rules: null })
    req.flush({})
    service
      .preview(
        { account: 1, external_id: '/mnt', kind: 'local' },
        [{ kind: 'include', expression: '*.pdf' }],
        100
      )
      .subscribe()
    req = http.expectOne(`${base}drives/preview/`)
    expect(req.request.body).toEqual({
      rules: [{ kind: 'include', expression: '*.pdf' }],
      limit: 100,
      account: 1,
      kind: 'local',
      external_id: '/mnt',
      root_path: '/',
      case_sensitive: false,
    })
    req.flush({})
  })

  it('tests paths', () => {
    service.testPath({ id: 4 }, '/a.pdf', null).subscribe()
    let req = http.expectOne(`${base}rules/test/`)
    expect(req.request.body).toEqual({ path: '/a.pdf', rules: null, drive: 4 })
    req.flush({})
    service
      .testPath(
        { account: 1, external_id: 'e', root_path: '/R', case_sensitive: true },
        '/a.pdf',
        []
      )
      .subscribe()
    req = http.expectOne(`${base}rules/test/`)
    expect(req.request.body).toEqual({
      path: '/a.pdf',
      rules: [],
      account: 1,
      external_id: 'e',
      root_path: '/R',
      case_sensitive: true,
    })
    req.flush({})
  })

  it('reads and changes the permissions of accounts and sources', () => {
    service.getPermissions({ type: 'account', id: 2, name: 'A' }).subscribe()
    http.expectOne(`${base}accounts/2/permissions/`).flush({})
    service
      .updatePermissions({ type: 'drive', id: 4, name: 'D' }, { inherit: true })
      .subscribe()
    const req = http.expectOne(`${base}drives/4/permissions/`)
    expect(req.request.method).toBe('PATCH')
    expect(req.request.body).toEqual({ inherit: true })
    req.flush({})
  })

  it('manages ignored files and reads document sources', () => {
    service.listIgnored(4, 2, 10).subscribe()
    http.expectOne(`${base}ignored/?drive=4&page=2&page_size=10`).flush({})
    service.ignore({ drive: 4, external_id: 'i', path: '/p.jpg' }).subscribe()
    expect(http.expectOne(`${base}ignored/`).request.method).toBe('POST')
    service.reinclude(9).subscribe()
    expect(http.expectOne(`${base}ignored/9/`).request.method).toBe('DELETE')
    service.documentSources(12).subscribe()
    http.expectOne(`${base}documents/12/`).flush({})
    service.retryFileOperation(12).subscribe()
    const retry = http.expectOne(`${base}documents/12/file-operation/retry/`)
    expect(retry.request.method).toBe('POST')
    retry.flush({})
  })

  it('lists and decides large changes of files', () => {
    service.fileChangeSummary().subscribe()
    http.expectOne(`${base}file-changes/summary/`).flush({})
    service.listFileChanges(2, 25).subscribe()
    http.expectOne(`${base}file-changes/?page=2&page_size=25`).flush({})
    service.confirmFileChanges({ all: true }).subscribe()
    const confirm = http.expectOne(`${base}file-changes/confirm/`)
    expect(confirm.request.body).toEqual({ all: true })
    confirm.flush({ count: 1 })
    service.rejectFileChanges({ documents: [3] }).subscribe()
    const reject = http.expectOne(`${base}file-changes/reject/`)
    expect(reject.request.body).toEqual({ documents: [3] })
    reject.flush({ count: 1 })
  })

  it('lists and decides files of deleted documents', () => {
    service.fileDeletionSummary().subscribe()
    http.expectOne(`${base}file-deletions/summary/`).flush({})
    service.listFileDeletions('failed', 2, 25).subscribe()
    http
      .expectOne(`${base}file-deletions/?status=failed&page=2&page_size=25`)
      .flush({})
    for (const decision of ['confirm', 'reject', 'retry', 'dismiss'] as const) {
      service.decideFileDeletions(decision, { documents: [3] }).subscribe()
      const request = http.expectOne(`${base}file-deletions/${decision}/`)
      expect(request.request.body).toEqual({ documents: [3] })
      request.flush({ count: 1 })
    }
    service.retryDeletedFile(12).subscribe()
    const retry = http.expectOne(`${base}documents/12/deleted-file/retry/`)
    expect(retry.request.method).toBe('POST')
    retry.flush({})
  })

  it('previews and sets dates from file names', () => {
    service.previewFilenameDates({ documents: [3] }).subscribe()
    const preview = http.expectOne(`${base}filename-dates/preview/`)
    expect(preview.request.body).toEqual({ documents: [3] })
    preview.flush({})
    service.setFilenameDates([3], true).subscribe()
    const start = http.expectOne(`${base}filename-dates/`)
    expect(start.request.body).toEqual({
      documents: [3],
      include_changed: true,
    })
    start.flush({ count: 1 })
  })

  it('previews and ignores files of documents', () => {
    service.previewIgnoreFiles({ documents: [3] }).subscribe()
    const preview = http.expectOne(`${base}ignore-files/preview/`)
    expect(preview.request.body).toEqual({ documents: [3] })
    preview.flush({})
    service.ignoreFiles([3]).subscribe()
    const start = http.expectOne(`${base}ignore-files/`)
    expect(start.request.body).toEqual({ documents: [3] })
    start.flush({ count: 1 })
  })

  it('searches for photos and decides on them', () => {
    const search = `${base}photos/search/`
    service.photoSearch().subscribe()
    http.expectOne({ url: search, method: 'GET' }).flush({})
    service.startPhotoSearch().subscribe()
    http.expectOne({ url: search, method: 'POST' }).flush({})
    service.stopPhotoSearch().subscribe()
    http.expectOne({ url: search, method: 'DELETE' }).flush({})
    service.foundPhotos('text').subscribe()
    http.expectOne(`${base}photos/?group=text`).flush({})
    service.decideOnPhotos([1], [2]).subscribe()
    const decide = http.expectOne(`${base}photos/`)
    expect(decide.request.body).toEqual({ ignore: [1], keep: [2] })
    decide.flush({ ignored: 1, kept: 1 })
  })

  it('orders storage paths and applies their rules', () => {
    service.orderStoragePaths([2, 1]).subscribe()
    const order = http.expectOne(`${base}storage-paths/order/`)
    expect(order.request.body).toEqual({ storage_paths: [2, 1] })
    order.flush(null)
    service.documentStoragePath(3).subscribe()
    const state = http.expectOne(`${base}documents/3/storage-path/`)
    expect(state.request.method).toBe('GET')
    state.flush({})
    service.setDocumentStoragePathMode(3, 'fixed').subscribe()
    const mode = http.expectOne(`${base}documents/3/storage-path/`)
    expect(mode.request.body).toEqual({ mode: 'fixed' })
    mode.flush({})
    service.previewStoragePathChecks({ documents: [3] }, true).subscribe()
    const preview = http.expectOne(`${base}storage-path-checks/preview/`)
    expect(preview.request.body).toEqual({
      documents: [3],
      include_fixed: true,
    })
    preview.flush({})
    service.checkStoragePaths([3], false).subscribe()
    const start = http.expectOne(`${base}storage-path-checks/`)
    expect(start.request.body).toEqual({ documents: [3], include_fixed: false })
    start.flush({ count: 1 })
  })

  it('previews and starts moving files to their storage path', () => {
    service.previewStorageMoves({ all: true, filters: {} }).subscribe()
    const preview = http.expectOne(`${base}storage-moves/preview/`)
    expect(preview.request.body).toEqual({ all: true, filters: {} })
    preview.flush({})
    service.moveToStoragePath([3]).subscribe()
    const start = http.expectOne(`${base}storage-moves/`)
    expect(start.request.body).toEqual({ documents: [3] })
    start.flush({})
  })
})
