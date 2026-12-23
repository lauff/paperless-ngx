import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { SourceAccount, SourceDrive } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { OwnSourcesPageComponent } from './own-sources-page.component'

const accounts = [
  {
    id: 1,
    adapter_type: 'onedrive',
    adapter_name: 'OneDrive',
    name: 'Private',
    kind: 'personal',
    owner_name: 'anna',
    permissions_confirmed: true,
  },
] as SourceAccount[]
const drives = [
  {
    id: 10,
    account: 1,
    account_name: 'Private',
    name: 'Documents',
    inherit_permissions: true,
    owner_name: 'anna',
    permissions_confirmed: true,
  },
  {
    id: 11,
    account: 2,
    account_name: '',
    name: 'Shared',
    inherit_permissions: false,
    owner_name: null,
    permissions_confirmed: true,
  },
] as SourceDrive[]

describe('OwnSourcesPageComponent', () => {
  let fixture: ComponentFixture<OwnSourcesPageComponent>
  let service: SourcesService
  let modalService: NgbModal
  let modal: NgbModalRef

  const all = (css: string) => fixture.debugElement.queryAll(By.css(css))

  function create() {
    fixture = TestBed.createComponent(OwnSourcesPageComponent)
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [OwnSourcesPageComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    modalService = TestBed.inject(NgbModal)
    modalService.activeInstances.subscribe((m) => (modal = m[m.length - 1]))
    jest.spyOn(service, 'listAccounts').mockReturnValue(of(accounts))
    jest.spyOn(service, 'listDrives').mockReturnValue(of(drives))
  })

  afterEach(() => modalService.dismissAll())

  it('lists the own accounts and sources with nothing but permissions', () => {
    create()
    expect(all('.own-accounts li')).toHaveLength(1)
    const rows = all('.own-drives li')
    expect(rows).toHaveLength(2)
    expect(rows[0].nativeElement.textContent).toContain('Owner: anna')
    expect(rows[1].nativeElement.textContent).toContain('visible to everybody')
    expect(rows[1].nativeElement.textContent).toContain('differs')
    expect(all('li button')).toHaveLength(3)
  })

  it('opens the permissions and reloads after saving', () => {
    create()
    all('.drive-permissions')[0].nativeElement.click()
    expect(modal.componentInstance.target()).toEqual({
      type: 'drive',
      id: 10,
      name: 'Documents',
    })
    modal.componentInstance.saved.emit()
    expect(service.listDrives).toHaveBeenCalledTimes(2)
    all('.account-permissions')[0].nativeElement.click()
    expect(modal.componentInstance.target().type).toBe('account')
  })

  it('shows an empty list and errors', () => {
    jest.spyOn(service, 'listAccounts').mockReturnValue(of([]))
    jest.spyOn(service, 'listDrives').mockReturnValue(of([]))
    create()
    expect(all('.no-drives')).toHaveLength(1)
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    jest
      .spyOn(service, 'listDrives')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.reload()
    expect(error).toHaveBeenCalled()
  })
})
