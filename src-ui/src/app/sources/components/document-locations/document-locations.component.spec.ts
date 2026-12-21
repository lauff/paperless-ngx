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
  DocumentLocation,
  DocumentSources,
  DocumentUpload,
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
  duplicate: true,
  locations: [
    location(),
    location({
      id: 2,
      drive: 4,
      drive_name: 'Server',
      adapter_type: 'local',
      external_id: 'inode-9',
      path: '/Copies/invoice.pdf',
      status: 'unreachable',
      web_url: null,
      preferred: false,
    }),
  ],
  upload: null,
}

function upload(overrides: Partial<DocumentUpload> = {}): DocumentSources {
  return {
    document: 12,
    external: false,
    indexed: false,
    blocked_operations: [],
    duplicate: false,
    locations: [],
    upload: {
      status: 'waiting',
      approval: 'inbox',
      approved: false,
      target: '/business/Invoices/ACME/2026/bill.pdf',
      drive: 3,
      drive_name: 'Business',
      error: '',
      attempts: 0,
      uploaded_at: null,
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

  it('lists all locations of a duplicate with links and status', () => {
    setup(false)
    expect(service.documentSources).toHaveBeenCalledWith(12)
    const items = fixture.debugElement.queryAll(By.css('.location'))
    expect(items).toHaveLength(2)
    expect(fixture.nativeElement.textContent).toContain('Original in 2 places')
    expect(fixture.debugElement.query(By.css('.duplicate-note'))).not.toBeNull()
    expect(items[0].query(By.css('.preferred'))).not.toBeNull()
    const link = items[0].query(By.css('.open-location')).nativeElement
    expect(link.getAttribute('href')).toBe('https://onedrive.test/invoice')
    expect(link.textContent).toContain('Open in OneDrive')
    expect(items[1].query(By.css('.open-location'))).toBeNull()
    expect(
      items[1].query(By.css('.location-status')).nativeElement.textContent
    ).toContain('unreachable')
    // ignoring is for admins only
    expect(fixture.debugElement.query(By.css('.ignore-location'))).toBeNull()
  })

  it('shows a single location without duplicate note', () => {
    setup(
      false,
      of({
        ...external,
        duplicate: false,
        locations: [location({ adapter_type: 'local' })],
      })
    )
    expect(fixture.nativeElement.textContent).toContain('Original in a source')
    expect(fixture.debugElement.query(By.css('.duplicate-note'))).toBeNull()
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
        duplicate: false,
        locations: [],
        upload: null,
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
    expect(buttons).toHaveLength(1) // only present locations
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

  it('shows the target of a waiting upload with the inbox hint', () => {
    setup(false, of(upload()))
    const card = fixture.debugElement.query(By.css('.sources-document-upload'))
    expect(card).not.toBeNull()
    expect(card.nativeElement.textContent).toContain('Upload to a source')
    expect(
      card.query(By.css('.upload-target')).nativeElement.textContent
    ).toContain('/business/Invoices/ACME/2026/bill.pdf')
    expect(
      card.query(By.css('.upload-status')).nativeElement.textContent
    ).toContain('waiting for approval')
    expect(
      card.query(By.css('.upload-hint')).nativeElement.textContent
    ).toContain('no inbox tag is left')
    expect(
      card.query(By.css('.approve-upload')).nativeElement.textContent
    ).toContain('Upload now')
    // no locations yet
    expect(fixture.debugElement.query(By.css('.location'))).toBeNull()
  })

  it('shows the manual hint and the error of a failed target', () => {
    setup(false, of(upload({ approval: 'manual' })))
    expect(
      fixture.debugElement.query(By.css('.upload-hint')).nativeElement
        .textContent
    ).toContain('after approval')
    ;(service.documentSources as jest.Mock).mockReturnValue(
      of(upload({ status: 'failed', target: null, error: 'No storage path' }))
    )
    fixture.componentRef.setInput('documentId', 13)
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.upload-error')).nativeElement
        .textContent
    ).toContain('No storage path')
    expect(fixture.debugElement.query(By.css('.upload-target'))).toBeNull()
    expect(
      fixture.debugElement.query(By.css('.approve-upload')).nativeElement
        .textContent
    ).toContain('Try again')
  })

  it.each(['queued', 'uploading'] as const)(
    'shows a %s upload without actions',
    (status) => {
      setup(false, of(upload({ status, approved: true })))
      expect(
        fixture.debugElement.query(By.css('.upload-status')).nativeElement
          .textContent
      ).toContain(status)
      expect(fixture.debugElement.query(By.css('.approve-upload'))).toBeNull()
      expect(fixture.debugElement.query(By.css('.upload-hint'))).toBeNull()
    }
  )

  it('does not offer approval without a target', () => {
    setup(false, of(upload({ target: null })))
    expect(component.canApprove()).toBe(false)
  })

  it('hides the upload card once the upload is done', () => {
    setup(
      false,
      of({
        ...external,
        upload: upload({ status: 'done', approved: true }).upload,
      })
    )
    expect(
      fixture.debugElement.query(By.css('.sources-document-upload'))
    ).toBeNull()
    expect(fixture.debugElement.queryAll(By.css('.location'))).toHaveLength(2)
  })

  it('approves an upload and reloads', () => {
    setup(false, of(upload()))
    const approve = jest
      .spyOn(service, 'approveUpload')
      .mockReturnValue(of(upload({ status: 'queued' }).upload))
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    fixture.debugElement.query(By.css('.approve-upload')).nativeElement.click()
    expect(approve).toHaveBeenCalledWith(12)
    expect(info).toHaveBeenCalled()
    expect(service.documentSources).toHaveBeenCalledTimes(2)
    expect(component.approving()).toBe(false)
  })

  it('reports a failed approval', () => {
    setup(false, of(upload()))
    jest
      .spyOn(service, 'approveUpload')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    component.approveUpload()
    expect(error).toHaveBeenCalled()
    expect(component.approving()).toBe(false)
  })

  it('does not approve without a document id', () => {
    setup(false, of(upload()))
    const approve = jest.spyOn(service, 'approveUpload')
    fixture.componentRef.setInput('documentId', undefined)
    fixture.detectChanges()
    component.approveUpload()
    expect(approve).not.toHaveBeenCalled()
    expect(component.uploadPending()).toBe(false)
    expect(component.canApprove()).toBe(false)
  })
})
