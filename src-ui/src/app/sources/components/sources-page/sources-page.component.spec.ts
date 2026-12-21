import { DatePipe } from '@angular/common'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import {
  ActivatedRoute,
  Router,
  convertToParamMap,
  provideRouter,
} from '@angular/router'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { Subject, of, throwError } from 'rxjs'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { ToastService } from 'src/app/services/toast.service'
import {
  SourceAccount,
  SourceAdapterType,
  SourceDrive,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { AddSourceDialogComponent } from '../add-source-dialog/add-source-dialog.component'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { WindowsAgentsComponent } from '../windows-agents/windows-agents.component'
import {
  SourcesPageComponent,
  browserNavigation,
} from './sources-page.component'

const caps = {
  push_notifications: false,
  stable_ids: true,
  upload: false,
  streaming: true,
  preview: true,
  interactive_auth: false,
}
const adapters: SourceAdapterType[] = [
  { type_key: 'local', display_name: 'Local folder', capabilities: caps },
  {
    type_key: 'onedrive',
    display_name: 'OneDrive',
    capabilities: { ...caps, interactive_auth: true },
  },
]
const accounts: SourceAccount[] = [
  {
    id: 1,
    adapter_type: 'local',
    adapter_name: 'Local folder',
    name: 'Server',
    kind: 'other',
    status: 'ok',
  },
  {
    id: 2,
    adapter_type: 'onedrive',
    adapter_name: 'OneDrive',
    name: 'Business',
    kind: 'business',
    username: 'm@example.test',
    status: 'reauth_required',
  },
]
const drives: SourceDrive[] = [
  {
    id: 10,
    account: 1,
    account_name: 'Server',
    kind: 'local',
    external_id: '/mnt/docs',
    root_path: '/',
    name: 'Documents',
    active: true,
    health: 'ok',
    rule_count: 3,
    ignored_count: 1,
    sync_state: {
      last_run: '2026-12-20T10:00:00Z',
      last_success: '2026-12-20T10:00:00Z',
      last_error: '',
      items_total: 42,
      last_counts: { created: 2, modified: 0 },
      warnings: ['The folder /mnt/docs is writable.'],
    },
  },
  {
    id: 11,
    account: 2,
    account_name: 'Business',
    kind: 'onedrive',
    external_id: 'b!1',
    root_path: '/Finance',
    name: 'Finance',
    web_url: 'https://onedrive.test',
    active: false,
    health: 'error',
    sync_state: {
      last_run: null,
      last_success: null,
      last_error: 'Token expired',
      items_total: 0,
      last_counts: {},
      warnings: [],
    },
  },
]

describe('SourcesPageComponent', () => {
  let fixture: ComponentFixture<SourcesPageComponent>
  let component: SourcesPageComponent
  let service: SourcesService
  let toast: ToastService
  let modalService: NgbModal
  let modal: NgbModalRef
  let queryParams: Record<string, string>

  beforeEach(() => {
    queryParams = {}
    TestBed.configureTestingModule({
      imports: [SourcesPageComponent],
      providers: [
        DatePipe,
        provideRouter([]),
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
        {
          provide: ActivatedRoute,
          useValue: {
            get snapshot() {
              return { queryParamMap: convertToParamMap(queryParams) }
            },
          },
        },
      ],
    })
    service = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    modalService = TestBed.inject(NgbModal)
    modalService.activeInstances.subscribe((m) => (modal = m[m.length - 1]))
    jest
      .spyOn(service, 'status')
      .mockReturnValue(of({ enabled: true, drives: [] }))
    jest.spyOn(service, 'listAccounts').mockReturnValue(of(accounts))
    jest.spyOn(service, 'listDrives').mockReturnValue(of(drives))
    jest.spyOn(service, 'adapters').mockReturnValue(of(adapters))
  })

  function create() {
    fixture = TestBed.createComponent(SourcesPageComponent)
    component = fixture.componentInstance
    fixture.detectChanges()
  }

  afterEach(() => modalService.dismissAll())

  it('lists accounts and sources with their status', () => {
    create()
    expect(component.loading()).toBe(false)
    expect(fixture.debugElement.queryAll(By.css('.accounts li'))).toHaveLength(
      2
    )
    const drivesEls = fixture.debugElement.queryAll(By.css('.drive'))
    expect(drivesEls).toHaveLength(2)
    const first = drivesEls[0].nativeElement.textContent
    expect(first).toContain('Documents')
    expect(first).toContain('42 files indexed')
    expect(first).toContain('created: 2')
    expect(first).not.toContain('modified: 0')
    expect(drivesEls[0].query(By.css('.drive-warning'))).not.toBeNull()
    expect(
      drivesEls[1].query(By.css('.drive-error')).nativeElement.textContent
    ).toContain('Token expired')
    expect(drivesEls[1].query(By.css('.sync-now')).nativeElement.disabled).toBe(
      true
    )
    expect(
      drivesEls[0].query(By.css('.drive-health')).nativeElement.className
    ).toContain('text-bg-success')
    expect(fixture.debugElement.query(By.css('.sources-disabled'))).toBeNull()
    // sign-in only for adapters with interactive auth
    expect(component.signInAdapters().map((a) => a.type_key)).toEqual([
      'onedrive',
    ])
    expect(fixture.debugElement.queryAll(By.css('.reauth'))).toHaveLength(1)
  })

  it('warns when syncing is disabled and shows empty states', () => {
    ;(service.status as jest.Mock).mockReturnValue(
      of({ enabled: false, drives: [] })
    )
    ;(service.listAccounts as jest.Mock).mockReturnValue(of([]))
    ;(service.listDrives as jest.Mock).mockReturnValue(of([]))
    create()
    expect(
      fixture.debugElement.query(By.css('.sources-disabled'))
    ).not.toBeNull()
    expect(fixture.debugElement.query(By.css('.no-accounts'))).not.toBeNull()
    expect(fixture.debugElement.query(By.css('.no-drives'))).not.toBeNull()
  })

  it('reports load errors', () => {
    ;(service.status as jest.Mock).mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    create()
    expect(error).toHaveBeenCalled()
    expect(component.loading()).toBe(false)
  })

  it('starts the sign-in and re-authentication in the browser', () => {
    create()
    const assign = jest
      .spyOn(browserNavigation, 'assign')
      .mockImplementation(() => {})
    jest
      .spyOn(service, 'connect')
      .mockReturnValue(of({ authorize_url: 'https://login.test/a' }))
    component.connect(adapters[1], 'personal')
    expect(service.connect).toHaveBeenCalledWith('onedrive', 'personal', null)
    expect(assign).toHaveBeenCalledWith('https://login.test/a')
    fixture.debugElement.query(By.css('.reauth')).nativeElement.click()
    expect(service.connect).toHaveBeenLastCalledWith('onedrive', 'business', 2)
    // adapter not installed: nothing happens
    component.reauthenticate({ ...accounts[1], adapter_type: 'gone' })
    expect(service.connect).toHaveBeenCalledTimes(2)
  })

  it('reports sign-in start errors', () => {
    create()
    jest.spyOn(service, 'connect').mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    component.connect(adapters[1], 'business')
    expect(error).toHaveBeenCalled()
  })

  it.each([
    [{ connected: '2' }, 'showInfo', 'Account connected'],
    [{ admin_consent: 'ok' }, 'showInfo', 'Admin consent'],
    [{ connect_error: 'access_denied' }, 'showError', 'access_denied'],
  ])(
    'shows the sign-in result %p and clears the URL',
    (params, method, text) => {
      queryParams = params
      const spy = jest.spyOn(toast, method as any)
      const navigate = jest
        .spyOn(TestBed.inject(Router), 'navigate')
        .mockResolvedValue(true)
      create()
      expect(spy).toHaveBeenCalledWith(expect.stringContaining(text))
      expect(navigate).toHaveBeenCalledWith(
        [],
        expect.objectContaining({ queryParams: {}, replaceUrl: true })
      )
    }
  )

  it('syncs a source now', () => {
    create()
    jest.spyOn(service, 'syncDrive').mockReturnValue(of({ task_id: 't' }))
    const info = jest.spyOn(toast, 'showInfo')
    fixture.debugElement.query(By.css('.sync-now')).nativeElement.click()
    expect(service.syncDrive).toHaveBeenCalledWith(10)
    expect(info).toHaveBeenCalledWith(expect.stringContaining('Documents'))
    expect(component.syncing().size).toBe(0)
  })

  it('keeps the button disabled while the sync request runs', () => {
    create()
    const pending = new Subject<{ task_id: string }>()
    jest.spyOn(service, 'syncDrive').mockReturnValue(pending)
    component.syncNow(drives[0])
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.sync-now')).nativeElement.disabled
    ).toBe(true)
    pending.next({ task_id: 't' })
    pending.complete()
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.sync-now')).nativeElement.disabled
    ).toBe(false)
  })

  it.each([
    [{ code: 'disabled' }, 'switched off'],
    [{}, 'could not be started'],
  ])('reports sync errors %p', (body, text) => {
    create()
    jest
      .spyOn(service, 'syncDrive')
      .mockReturnValue(throwError(() => ({ error: body })))
    const error = jest.spyOn(toast, 'showError')
    component.syncNow(drives[0])
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining(text),
      expect.anything()
    )
  })

  it('toggles a source', () => {
    create()
    const update = jest
      .spyOn(service, 'updateDrive')
      .mockReturnValue(of(drives[0]))
    fixture.debugElement
      .query(By.css('.toggle-active'))
      .nativeElement.dispatchEvent(new Event('change'))
    expect(update).toHaveBeenCalledWith(10, { active: false })
    expect(service.listDrives).toHaveBeenCalledTimes(2)
    update.mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    component.toggleActive(drives[1])
    expect(error).toHaveBeenCalled()
  })

  it('removes a source after confirmation, saying files stay untouched', () => {
    create()
    const del = jest
      .spyOn(service, 'deleteDrive')
      .mockReturnValue(of(undefined))
    fixture.debugElement.query(By.css('.delete-drive')).nativeElement.click()
    expect(modal.componentInstance).toBeInstanceOf(ConfirmDialogComponent)
    expect(modal.componentInstance.message).toContain('not touched')
    modal.componentInstance.confirmClicked.emit()
    expect(del).toHaveBeenCalledWith(10)
    expect(service.listDrives).toHaveBeenCalledTimes(2)
  })

  it('keeps the confirm dialog open on delete errors', () => {
    create()
    jest.spyOn(service, 'deleteDrive').mockReturnValue(throwError(() => ({})))
    jest.spyOn(service, 'deleteAccount').mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    component.deleteDrive(drives[0])
    modal.componentInstance.confirmClicked.emit()
    expect(modal.componentInstance.buttonsEnabled()).toBe(true)
    component.deleteAccount(accounts[0])
    modal.componentInstance.confirmClicked.emit()
    expect(error).toHaveBeenCalledTimes(2)
  })

  it('removes an account after confirmation', () => {
    create()
    const del = jest
      .spyOn(service, 'deleteAccount')
      .mockReturnValue(of(undefined))
    fixture.debugElement.query(By.css('.delete-account')).nativeElement.click()
    expect(modal.componentInstance.messageBold).toContain('Server')
    modal.componentInstance.confirmClicked.emit()
    expect(del).toHaveBeenCalledWith(1)
  })

  it('opens the add-source dialog with accounts and adapters', () => {
    create()
    jest.spyOn(service, 'defaultRules').mockReturnValue(of([]))
    const info = jest.spyOn(toast, 'showInfo')
    fixture.debugElement.query(By.css('.add-source')).nativeElement.click()
    const dialog = modal.componentInstance as AddSourceDialogComponent
    expect(dialog).toBeInstanceOf(AddSourceDialogComponent)
    expect(dialog.accounts()).toEqual(accounts)
    expect(dialog.adapters()).toEqual(adapters)
    dialog.succeeded.emit(drives[0])
    expect(info).toHaveBeenCalledWith(expect.stringContaining('Documents'))
    expect(service.listDrives).toHaveBeenCalledTimes(2)
  })

  it('opens the rules dialog and reloads when it closes', () => {
    create()
    jest.spyOn(service, 'getRules').mockReturnValue(of([]))
    jest
      .spyOn(service, 'listIgnored')
      .mockReturnValue(
        of({ count: 0, next: null, previous: null, results: [] })
      )
    fixture.debugElement.query(By.css('.edit-rules')).nativeElement.click()
    const dialog = modal.componentInstance as DriveRulesDialogComponent
    expect(dialog).toBeInstanceOf(DriveRulesDialogComponent)
    expect(dialog.drive()).toEqual(drives[0])
    modal.close(true)
    expect(service.listDrives).toHaveBeenCalledTimes(2)
  })

  it('maps health to badge classes', () => {
    create()
    expect(component.healthClass('reauth_required')).toBe('text-bg-warning')
    expect(component.healthClass('error')).toBe('text-bg-danger')
    expect(component.healthClass('offline')).toBe('text-bg-warning')
    expect(component.healthClass('never')).toBe('text-bg-secondary')
    expect(component.adapterOf(accounts[1])?.display_name).toBe('OneDrive')
  })

  describe('with the Windows agent installed', () => {
    const agentAdapter: SourceAdapterType = {
      type_key: 'windows_agent',
      display_name: 'Windows PC',
      capabilities: { ...caps, push_notifications: true },
    }
    const agentAccount: SourceAccount = {
      id: 3,
      adapter_type: 'windows_agent',
      adapter_name: 'Windows PC',
      name: 'Office PC',
      kind: 'other',
      status: 'ok',
    }

    beforeEach(() => {
      ;(service.adapters as jest.Mock).mockReturnValue(
        of([...adapters, agentAdapter])
      )
      ;(service.listAccounts as jest.Mock).mockReturnValue(
        of([...accounts, agentAccount])
      )
      jest
        .spyOn(TestBed.inject(WindowsAgentService), 'listDevices')
        .mockReturnValue(of([]))
    })

    it('shows the Windows PCs card and lists PCs only there', () => {
      create()
      expect(component.hasWindowsAgent()).toBe(true)
      expect(
        fixture.debugElement.query(By.directive(WindowsAgentsComponent))
      ).not.toBeNull()
      expect(
        fixture.debugElement.queryAll(By.css('.accounts li'))
      ).toHaveLength(2)
      expect(component.listedAccounts().map((a) => a.id)).toEqual([1, 2])
    })

    it('reloads the sources when the Windows PCs change', () => {
      create()
      fixture.debugElement
        .query(By.directive(WindowsAgentsComponent))
        .componentInstance.changed.emit()
      expect(service.listDrives).toHaveBeenCalledTimes(2)
    })

    it('does not offer Windows PCs in the add-source dialog', () => {
      create()
      jest.spyOn(service, 'defaultRules').mockReturnValue(of([]))
      fixture.debugElement.query(By.css('.add-source')).nativeElement.click()
      const dialog = modal.componentInstance as AddSourceDialogComponent
      expect(dialog.accounts()).toEqual(accounts)
      expect(dialog.adapters()).toEqual(adapters)
    })
  })

  it('hides the Windows PCs card without the agent adapter', () => {
    create()
    expect(component.hasWindowsAgent()).toBe(false)
    expect(
      fixture.debugElement.query(By.directive(WindowsAgentsComponent))
    ).toBeNull()
  })
})
