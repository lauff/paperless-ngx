import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { User } from 'src/app/data/user'
import { PermissionsService } from 'src/app/services/permissions.service'
import { ToastService } from 'src/app/services/toast.service'
import {
  DeletedFile,
  DocumentLocation,
  DocumentSources,
  FileOperation,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { DocumentLocationsComponent } from './document-locations.component'

function location(overrides: Partial<DocumentLocation> = {}): DocumentLocation {
  return {
    id: 1,
    drive: 3,
    drive_name: 'Business',
    drive_short_name: 'business',
    drive_active: true,
    account_name: 'Work',
    adapter_type: 'onedrive',
    external_id: 'item-1',
    path: '/Tax/2024/invoice.pdf',
    file_name: 'invoice.pdf',
    status: 'present',
    size: 100,
    modified: null,
    last_seen: null,
    web_url: 'https://onedrive.test/invoice',
    preferred: true,
    ...overrides,
  }
}

const external: DocumentSources = {
  document: 12,
  external: true,
  indexed: true,
  blocked_operations: ['edit_pdf'],
  locations: [location()],
  file_operation: null,
}

function planned(overrides: Partial<FileOperation> = {}): DocumentSources {
  return {
    ...external,
    file_operation: {
      status: 'waiting',
      kind: 'move',
      cause: 'change',
      target: '/business/Invoices/ACME/2026/bill.pdf',
      drive: 3,
      drive_name: 'Business',
      error: '',
      attempts: 0,
      finished_at: null,
      can_retry: false,
      ...overrides,
    },
  }
}

describe('DocumentLocationsComponent', () => {
  let fixture: ComponentFixture<DocumentLocationsComponent>
  let component: DocumentLocationsComponent
  let service: SourcesService
  let modal: NgbModalRef

  function setup(admin: boolean, response = of(external)) {
    TestBed.configureTestingModule({
      imports: [DocumentLocationsComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    TestBed.inject(PermissionsService).initialize([], {
      id: 1,
      is_staff: admin,
      is_superuser: false,
    } as User)
    service = TestBed.inject(SourcesService)
    jest.spyOn(service, 'documentSources').mockReturnValue(response)
    TestBed.inject(NgbModal).activeInstances.subscribe(
      (m) => (modal = m[m.length - 1])
    )
    fixture = TestBed.createComponent(DocumentLocationsComponent)
    component = fixture.componentInstance
    fixture.componentRef.setInput('documentId', 12)
    fixture.detectChanges()
  }

  afterEach(() => TestBed.inject(NgbModal).dismissAll())

  it('shows the file with a link', () => {
    setup(false)
    expect(service.documentSources).toHaveBeenCalledWith(12)
    const items = fixture.debugElement.queryAll(By.css('.location'))
    expect(items).toHaveLength(1)
    expect(fixture.nativeElement.textContent).toContain('Original in a source')
    const link = items[0].query(By.css('.open-location')).nativeElement
    expect(link.getAttribute('href')).toBe('https://onedrive.test/invoice')
    expect(link.textContent).toContain('Open in OneDrive')
    expect(items[0].query(By.css('.location-status'))).toBeNull()
    // ignoring is for admins only
    expect(fixture.debugElement.query(By.css('.ignore-location'))).toBeNull()
  })

  it('shows the status of a file that cannot be read', () => {
    setup(
      true,
      of({
        ...external,
        locations: [
          location({
            adapter_type: 'local',
            status: 'unreachable',
            web_url: null,
          }),
        ],
      })
    )
    const item = fixture.debugElement.query(By.css('.location'))
    expect(item.query(By.css('.open-location'))).toBeNull()
    expect(
      item.query(By.css('.location-status')).nativeElement.textContent
    ).toContain('unreachable')
    expect(item.query(By.css('.ignore-location'))).toBeNull()
    expect(component.openLabel(location({ adapter_type: 'local' }))).toBe(
      'Open in source'
    )
  })

  it('renders nothing for documents stored by paperless or on errors', () => {
    setup(
      false,
      of({
        document: 12,
        external: false,
        indexed: false,
        blocked_operations: [],
        locations: [],
        file_operation: null,
      })
    )
    expect(fixture.nativeElement.textContent.trim()).toBe('')
    ;(service.documentSources as jest.Mock).mockReturnValue(
      throwError(() => ({ status: 404 }))
    )
    fixture.componentRef.setInput('documentId', 13)
    fixture.detectChanges()
    expect(component.sources()).toBeNull()
  })

  it('does not load without a document id', () => {
    setup(false)
    ;(service.documentSources as jest.Mock).mockClear()
    fixture.componentRef.setInput('documentId', undefined)
    fixture.detectChanges()
    expect(service.documentSources).not.toHaveBeenCalled()
    expect(component.sources()).toBeNull()
  })

  it('ignores a file after confirmation and reloads', () => {
    setup(true)
    const ignore = jest.spyOn(service, 'ignore').mockReturnValue(of(null))
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    const buttons = fixture.debugElement.queryAll(By.css('.ignore-location'))
    expect(buttons).toHaveLength(1)
    buttons[0].nativeElement.click()
    expect(modal.componentInstance.message).toContain('stays untouched')
    modal.componentInstance.confirmClicked.emit()
    expect(ignore).toHaveBeenCalledWith({
      drive: 3,
      external_id: 'item-1',
      path: '/Tax/2024/invoice.pdf',
    })
    expect(info).toHaveBeenCalledWith(
      expect.stringContaining('/Tax/2024/invoice.pdf')
    )
    expect(service.documentSources).toHaveBeenCalledTimes(2)
  })

  it('keeps the dialog open when ignoring fails', () => {
    setup(true)
    jest.spyOn(service, 'ignore').mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    component.ignore(external.locations[0])
    modal.componentInstance.confirmClicked.emit()
    expect(error).toHaveBeenCalled()
    expect(modal.componentInstance.buttonsEnabled()).toBe(true)
  })

  const text = (css: string): string | undefined =>
    fixture.debugElement.query(By.css(css))?.nativeElement.textContent.trim()

  it.each([
    ['waiting', 'move', 'change', 'waiting', 'no inbox tag is left'],
    ['waiting', 'upload', 'change', 'waiting', 'stored in the source'],
    ['confirm', 'move', 'change', 'waiting', 'administrator'],
    ['collected', 'move', 'indexing', 'planned', 'are indexed'],
    ['collected', 'move', 'change', 'planned', undefined],
    ['queued', 'move', 'change', 'planned', undefined],
    ['running', 'move', 'change', 'running', undefined],
    ['refused', 'move', 'change', 'only in Paperless', 'keeps its name'],
    ['refused', 'upload', 'change', 'only in Paperless', 'stays in Paperless'],
    ['failed', 'move', 'change', 'not possible', undefined],
    ['running', 'transfer', 'change', 'running', undefined],
    ['queued', 'store', 'change', 'planned', undefined],
  ] as const)(
    'explains the state %s (%s, %s)',
    (status, kind, cause, label, hint) => {
      setup(false, of(planned({ status, kind, cause })))
      expect(text('.operation-status')).toBe(label)
      expect(text('.operation-target')).toContain(
        '/business/Invoices/ACME/2026/bill.pdf'
      )
      if (hint) expect(text('.operation-hint')).toContain(hint)
      else expect(text('.operation-hint')).toBeUndefined()
      expect(text('.sources-file-operation')).toContain(
        {
          upload: 'Upload to a source',
          move: 'Rename or move the file',
          transfer: 'Move the file to another source',
          store: 'Move the file into Paperless',
        }[kind]
      )
      expect(text('.retry-operation')).toBeUndefined()
      expect(text('.location')).toContain('/Tax/2024/invoice.pdf')
    }
  )

  it('shows the error of an invalid target', () => {
    setup(
      false,
      of(planned({ status: 'failed', target: null, error: 'No file name' }))
    )
    expect(text('.operation-error')).toBe('No file name')
    expect(text('.operation-target')).toBeUndefined()
  })

  it('hides the card once the file is at its place', () => {
    setup(false, of(planned({ status: 'done' })))
    expect(text('.sources-file-operation')).toBeUndefined()
    expect(text('.location')).toBeDefined()
  })

  it('tries again and reloads', () => {
    setup(false, of(planned({ status: 'refused', can_retry: true })))
    const retry = jest
      .spyOn(service, 'retryFileOperation')
      .mockReturnValue(of(null))
    fixture.debugElement.query(By.css('.retry-operation')).nativeElement.click()
    expect(retry).toHaveBeenCalledWith(12)
    expect(service.documentSources).toHaveBeenCalledTimes(2)
    expect(component.retrying()).toBe(false)
  })

  it('reports a failed retry', () => {
    setup(false, of(planned({ status: 'failed', can_retry: true })))
    jest
      .spyOn(service, 'retryFileOperation')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    component.retry()
    expect(error).toHaveBeenCalled()
    expect(component.retrying()).toBe(false)
  })

  it('does not try again without a document id', () => {
    setup(false, of(planned({ status: 'failed' })))
    const retry = jest.spyOn(service, 'retryFileOperation')
    fixture.componentRef.setInput('documentId', undefined)
    fixture.detectChanges()
    component.retry()
    expect(retry).not.toHaveBeenCalled()
    expect(component.operation()).toBeNull()
  })

  describe('file of a restored document', () => {
    const deleted = (overrides: Partial<DeletedFile> = {}) =>
      of({
        ...external,
        external: false,
        locations: [],
        deleted_file: {
          status: 'failed',
          place: 'recycle_bin',
          path: '/Tax/a.pdf',
          error: 'from the server',
          can_retry: true,
          ...overrides,
        } as DeletedFile,
      })

    it('has to be restored by hand', () => {
      setup(false, deleted())
      expect(text('.deleted-path')).toBe('/Tax/a.pdf')
      expect(text('.deleted-hint')).toContain('has to be restored there')
      const retry = jest
        .spyOn(service, 'retryDeletedFile')
        .mockReturnValue(of(null))
      fixture.debugElement.query(By.css('.retry-deleted')).nativeElement.click()
      expect(retry).toHaveBeenCalledWith(12)
      expect(service.documentSources).toHaveBeenCalledTimes(2)
    })

    it('is gone', () => {
      setup(false, deleted({ place: 'gone', can_retry: false }))
      expect(text('.deleted-hint')).toContain('deleted for good')
      expect(text('.retry-deleted')).toBeUndefined()
    })

    it('is coming back or failed for another reason', () => {
      setup(false, deleted({ status: 'queued', error: 'offline' }))
      expect(text('.sources-deleted-file')).toContain('is being restored')
      expect(text('.deleted-hint')).toBe('offline')
      expect(
        component.deletedHint({
          status: 'failed',
          place: 'trash_folder',
          error: 'x',
        } as DeletedFile)
      ).toBe('x')
    })
  })
})
