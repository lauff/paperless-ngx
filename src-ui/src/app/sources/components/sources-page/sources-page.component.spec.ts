import { Clipboard } from '@angular/cdk/clipboard'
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
import { ToastService } from 'src/app/services/toast.service'
import {
  SourceAccount,
  SourceAdapterType,
  SourceDrive,
  nameKey,
} from '../../data/sources'
import { SourceMode } from '../../data/storage-location'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { AddSourceDialogComponent } from '../add-source-dialog/add-source-dialog.component'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { PhotoSearchDialogComponent } from '../photo-search-dialog/photo-search-dialog.component'
import { ProblemsDialogComponent } from '../problems-dialog/problems-dialog.component'
import { RemoveSourceDialogComponent } from '../remove-source-dialog/remove-source-dialog.component'
import { WindowsAgentsComponent } from '../windows-agents/windows-agents.component'
import {
  BACKLOG_REFRESH_MS,
  COPIED_MS,
  REMOVAL_REFRESH_MS,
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

  it('shows owners and opens the permissions', () => {
    jest.spyOn(service, 'listAccounts').mockReturnValue(
      of([
        { ...accounts[0], owner_name: 'markus', permissions_confirmed: true },
        { ...accounts[1], owner_name: 'markus', permissions_confirmed: false },
      ])
    )
    create()
    const rows = fixture.debugElement.queryAll(By.css('.accounts li'))
    expect(rows[0].nativeElement.textContent).toContain('Owner: markus')
    expect(rows[1].nativeElement.textContent).toContain('not confirmed yet')
    rows[1].query(By.css('.account-permissions')).nativeElement.click()
    expect(modal.componentInstance.target()).toMatchObject({
      type: 'account',
      id: 2,
    })
    modal.componentInstance.saved.emit()
    expect(service.listDrives).toHaveBeenCalledTimes(2)
    fixture.debugElement
      .query(By.css('.drive-permissions'))
      .nativeElement.click()
    expect(modal.componentInstance.target()).toEqual({
      type: 'drive',
      id: 10,
      name: 'Documents',
    })
  })

  describe('short names', () => {
    const named: SourceDrive[] = [
      { ...drives[0], short_name: 'documents' },
      { ...drives[1], short_name: 'finance-old' },
    ]

    beforeEach(() => {
      jest.useFakeTimers()
      ;(service.listDrives as jest.Mock).mockReturnValue(of(named))
    })
    afterEach(() => jest.useRealTimers())

    const rows = () =>
      fixture.debugElement.queryAll(By.css('.drive-short-name'))
    const status = (row: number) =>
      rows()[row].query(By.css('.short-name-copied')).nativeElement.textContent

    it('shows the short name of every source, also inactive ones', () => {
      create()
      expect(
        rows().map((r) => r.query(By.css('code')).nativeElement.textContent)
      ).toEqual(['documents', 'finance-old'])
    })

    it('copies the short name and confirms it for a moment', () => {
      create()
      const copy = jest
        .spyOn(TestBed.inject(Clipboard), 'copy')
        .mockReturnValue(true)
      const click = (row: number) => {
        rows()[row].query(By.css('.copy-short-name')).nativeElement.click()
        fixture.detectChanges()
      }
      click(0)
      expect(copy).toHaveBeenCalledWith('documents')
      expect(status(0)).toBe('Copied')
      expect(status(1)).toBe('')
      // a second copy restarts the time
      jest.advanceTimersByTime(COPIED_MS - 1)
      click(1)
      expect(copy).toHaveBeenLastCalledWith('finance-old')
      jest.advanceTimersByTime(COPIED_MS - 1)
      fixture.detectChanges()
      expect(status(0)).toBe('')
      expect(status(1)).toBe('Copied')
      jest.advanceTimersByTime(1)
      fixture.detectChanges()
      expect(status(1)).toBe('')
    })

    it('reports a failed copy', () => {
      create()
      jest.spyOn(TestBed.inject(Clipboard), 'copy').mockReturnValue(false)
      const error = jest.spyOn(toast, 'showError')
      component.copyShortName(named[0])
      expect(error).toHaveBeenCalledWith('Copying failed.')
      expect(component.copiedShortName()).toBeNull()
    })

    it('explains it with a path filter', () => {
      create()
      const hint = () => fixture.debugElement.query(By.css('.short-name-hint'))
      expect(hint().nativeElement.textContent).toContain('/documents/*.pdf')
      component.drives.set([])
      fixture.detectChanges()
      expect(hint()).toBeNull()
    })
  })

  describe('modes', () => {
    const modes: SourceMode[] = ['read_only', 'upload_only', 'move_rename']
    const row = () => fixture.debugElement.query(By.css('.drive-mode'))
    const setup = (
      drive: Partial<SourceDrive>,
      capabilities: Partial<SourceAdapterType['capabilities']>
    ) => {
      ;(service.adapters as jest.Mock).mockReturnValue(
        of(
          adapters.map((a) => ({
            ...a,
            capabilities: { ...a.capabilities, ...capabilities },
          }))
        )
      )
      ;(service.listDrives as jest.Mock).mockReturnValue(
        of([{ ...drives[0], mode: 'read_only', ...drive }])
      )
      create()
    }
    const choose = (mode: SourceMode) => {
      const select = row().query(By.css('select')).nativeElement
      select.value = mode
      select.dispatchEvent(new Event('change'))
      fixture.detectChanges()
      return select as HTMLSelectElement
    }

    it('offers the modes of the adapter and saves the selected one', () => {
      setup({}, { modes })
      expect(
        row()
          .queryAll(By.css('option'))
          .map((o) => o.nativeElement.textContent)
      ).toEqual(['Read Only', 'Upload Only', 'Move-Rename'])
      const update = jest
        .spyOn(service, 'updateDrive')
        .mockReturnValue(
          of({ ...drives[0], mode: 'upload_only', mode_needs_sign_in: true })
        )
      choose('upload_only')
      expect(update).toHaveBeenCalledWith(drives[0].id, { mode: 'upload_only' })
      expect(component.drives()[0].mode).toBe('upload_only')
      // write permission is missing: sign in again
      const connect = jest.spyOn(component, 'reauthenticate').mockReturnValue()
      row().query(By.css('.mode-reauth')).nativeElement.click()
      expect(connect).toHaveBeenCalledWith(
        accounts.find((a) => a.id === drives[0].account)
      )
    })

    it('keeps the mode if saving fails', () => {
      setup({}, { modes })
      jest
        .spyOn(service, 'updateDrive')
        .mockReturnValue(throwError(() => new Error('no')))
      const error = jest.spyOn(toast, 'showError')
      const select = choose('move_rename')
      expect(error).toHaveBeenCalled()
      expect(select.value).toBe('read_only')
      expect(component.drives()[0].mode).toBe('read_only')
    })

    it('only shows the mode where it cannot be changed here', () => {
      setup({ mode: 'upload_only' }, { modes, external_mode: true })
      expect(row().query(By.css('select'))).toBeNull()
      const badge = row().query(By.css('.mode-badge')).nativeElement
      expect(badge.textContent).toBe('Upload Only')
      expect(badge.title).toContain('set on the PC')
      expect(component.modesOf({ ...drives[0], mode: undefined })).toBeNull()
    })

    describe('trash folder', () => {
      const all: SourceMode[] = [...modes, 'move_rename_delete']
      const query = (css: string) => fixture.debugElement.query(By.css(css))
      const respond = (changes: Partial<SourceDrive>) =>
        jest
          .spyOn(service, 'updateDrive')
          .mockReturnValue(of({ ...drives[0], ...changes }))

      it('is offered only where it is used', () => {
        setup({ mode: 'upload_only' }, { modes: all, trash_folder: true })
        expect(query('.drive-trash')).toBeNull()
        respond({
          mode: 'move_rename_delete',
          trash_folder: '/.paperless-trash',
        })
        choose('move_rename_delete')
        expect(query('.trash-folder').nativeElement.value).toBe(
          '/.paperless-trash'
        )
        expect(query('.trash-off')).toBeNull()
        setup(
          { mode: 'move_rename_delete' },
          { modes: all, trash_folder: false }
        )
        expect(query('.drive-trash')).toBeNull()
      })

      it('can be switched off and on, and renamed', () => {
        setup(
          { mode: 'move_rename_delete', trash_folder: '/Bin' },
          { modes: all, trash_folder: true }
        )
        let update = respond({ trash_folder: '' })
        query('.use-trash-folder').nativeElement.click()
        fixture.detectChanges()
        expect(update).toHaveBeenCalledWith(drives[0].id, { trash_folder: '' })
        expect(query('.trash-off')).not.toBeNull()
        update = respond({ trash_folder: '/.paperless-trash' })
        query('.use-trash-folder').nativeElement.click()
        fixture.detectChanges()
        expect(update).toHaveBeenLastCalledWith(drives[0].id, {
          trash_folder: '/.paperless-trash',
        })
        respond({ trash_folder: '/Old/Bin' })
        const input = query('.trash-folder').nativeElement
        input.value = 'Old/Bin'
        input.dispatchEvent(new Event('change'))
        expect(input.value).toBe('/Old/Bin')
        update.mockClear()
        component.changeTrashFolder(component.drives()[0], '/Old/Bin', input)
        expect(update).not.toHaveBeenCalled()
      })

      it('keeps the old value if saving fails', () => {
        setup(
          { mode: 'move_rename_delete', trash_folder: '/Bin' },
          { modes: all, trash_folder: true }
        )
        jest
          .spyOn(service, 'updateDrive')
          .mockReturnValue(throwError(() => new Error('no')))
        const error = jest.spyOn(toast, 'showError')
        const box = query('.use-trash-folder').nativeElement
        box.click()
        expect(box.checked).toBe(true)
        const input = query('.trash-folder').nativeElement
        input.value = '/Indexed'
        input.dispatchEvent(new Event('change'))
        expect(input.value).toBe('/Bin')
        expect(error).toHaveBeenCalledTimes(2)
      })
    })

    it('shows a mode the adapter no longer supports', () => {
      setup({ mode: 'move_rename_delete' }, { modes: ['read_only'] })
      expect(row().query(By.css('select')).nativeElement.value).toBe(
        'move_rename_delete'
      )
      component.adapters.set([adapters[0]])
      fixture.detectChanges()
      expect(row().query(By.css('.mode-badge')).nativeElement.title).toBe('')
    })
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

  it('labels accounts by their sign-in name, the display name second', () => {
    create()
    const labels = fixture.debugElement
      .queryAll(By.css('.account-label'))
      .map((e) => e.nativeElement.textContent.trim())
    expect(labels).toEqual(['Server', 'm@example.test'])
    const details = fixture.debugElement
      .queryAll(By.css('.account-details'))
      .map((e) => e.nativeElement.textContent.replace(/\s+/g, ' ').trim())
    expect(details).toEqual(['Local folder', 'Business · OneDrive'])
    const driveAccounts = fixture.debugElement
      .queryAll(By.css('.drive-account'))
      .map((e) => e.nativeElement.textContent.trim())
    expect(driveAccounts).toEqual(['Server', 'm@example.test'])
  })

  it('falls back to the account name of a drive without a loaded account', () => {
    create()
    expect(component.driveAccountLabel({ ...drives[0], account: 99 })).toBe(
      'Server'
    )
  })

  describe('rename', () => {
    function input(): HTMLInputElement {
      return fixture.debugElement.query(By.css('.rename-drive-input'))
        .nativeElement
    }

    function type(value: string) {
      const el = input()
      el.value = value
      el.dispatchEvent(new Event('input'))
      fixture.detectChanges()
    }

    function errorText(): string | undefined {
      return fixture.debugElement
        .query(By.css('.rename-drive-error'))
        ?.nativeElement.textContent.trim()
    }

    beforeEach(() => {
      create()
      fixture.debugElement
        .queryAll(By.css('.rename-drive'))[0]
        .nativeElement.click()
      fixture.detectChanges()
    })

    it('renames a source inline and keeps the short name', () => {
      const update = jest
        .spyOn(service, 'updateDrive')
        .mockReturnValue(of({ ...drives[0], name: 'Invoices' }))
      expect(input().value).toBe('Documents')
      type('  Invoices ')
      input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
      fixture.detectChanges()
      expect(update).toHaveBeenCalledWith(10, { name: 'Invoices' })
      expect(component.renaming()).toBeNull()
      expect(fixture.nativeElement.textContent).toContain('Invoices')
      expect(service.listDrives).toHaveBeenCalledTimes(1)
    })

    it('refuses a name another source uses, ignoring case and spaces', () => {
      const update = jest.spyOn(service, 'updateDrive')
      type(' finance ')
      fixture.debugElement
        .query(By.css('.save-rename-drive'))
        .nativeElement.click()
      fixture.detectChanges()
      expect(update).not.toHaveBeenCalled()
      expect(errorText()).toBe('A source with this name already exists.')
      expect(input().classList).toContain('is-invalid')
      // typing clears the error
      type('Finance 2')
      expect(errorText()).toBeUndefined()
    })

    it('refuses an empty name', () => {
      const update = jest.spyOn(service, 'updateDrive')
      type('   ')
      component.saveRename(drives[0])
      fixture.detectChanges()
      expect(update).not.toHaveBeenCalled()
      expect(errorText()).toBe('Please enter a name.')
    })

    it('closes without saving when the name is unchanged or on cancel', () => {
      const update = jest.spyOn(service, 'updateDrive')
      component.saveRename(drives[0])
      expect(component.renaming()).toBeNull()
      component.startRename(drives[0])
      fixture.detectChanges()
      input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
      expect(component.renaming()).toBeNull()
      expect(update).not.toHaveBeenCalled()
    })

    it('shows the duplicate error the server reports', () => {
      jest.spyOn(service, 'updateDrive').mockReturnValue(
        throwError(() => ({
          status: 400,
          error: { name: ['A source with this name already exists.'] },
        }))
      )
      type('Archive')
      component.saveRename(drives[0])
      fixture.detectChanges()
      expect(component.renaming()).toBe(10)
      expect(errorText()).toBe('A source with this name already exists.')
      expect(component.renameSaving()).toBe(false)
    })

    it('shows other field errors and reports other failures as a toast', () => {
      const update = jest.spyOn(service, 'updateDrive').mockReturnValue(
        throwError(() => ({
          status: 400,
          error: {
            name: ['Ensure this field has no more than 256 characters.'],
          },
        }))
      )
      type('Archive')
      component.saveRename(drives[0])
      fixture.detectChanges()
      expect(errorText()).toContain('256')
      update.mockReturnValue(throwError(() => ({ status: 500 })))
      const error = jest.spyOn(toast, 'showError')
      component.saveRename(drives[0])
      expect(error).toHaveBeenCalled()
    })

    it('compares names case-insensitively and trimmed', () => {
      expect(nameKey('  Büro ')).toBe(nameKey('BÜRO'))
      expect(component.nameTaken('FINANCE', 10)).toBe(true)
      expect(component.nameTaken('finance', 11)).toBe(false)
    })
  })

  it('removes a source through the dialog and reloads', () => {
    create()
    const remove = jest.spyOn(service, 'remove').mockReturnValue(of(null))
    fixture.debugElement.query(By.css('.delete-drive')).nativeElement.click()
    const dialog: RemoveSourceDialogComponent = modal.componentInstance
    expect(dialog).toBeInstanceOf(RemoveSourceDialogComponent)
    expect(dialog.question()).toContain('Documents')
    dialog.confirm()
    expect(remove).toHaveBeenCalledWith(
      { type: 'drive', id: 10, name: 'Documents' },
      false
    )
    expect(service.listDrives).toHaveBeenCalledTimes(2)
  })

  it('removes an account through the dialog', () => {
    create()
    const remove = jest.spyOn(service, 'remove').mockReturnValue(of(null))
    fixture.debugElement.query(By.css('.delete-account')).nativeElement.click()
    const dialog: RemoveSourceDialogComponent = modal.componentInstance
    expect(dialog.question()).toContain('Server')
    dialog.confirm()
    expect(remove).toHaveBeenCalledWith(
      { type: 'account', id: 1, name: 'Server' },
      false
    )
  })

  it('locks what is being removed and refreshes until it is gone', () => {
    jest.useFakeTimers()
    try {
      const listDrives = jest
        .spyOn(service, 'listDrives')
        .mockReturnValue(
          of([{ ...drives[0], active: false, health: 'removing' }, drives[1]])
        )
      const listAccounts = jest
        .spyOn(service, 'listAccounts')
        .mockReturnValue(of([{ ...accounts[1], removing: true }]))
      create()
      const row = fixture.debugElement.query(By.css('.drive'))
      expect(row.nativeElement.textContent).toContain('Being removed')
      for (const button of ['.edit-rules', '.sync-now', '.rename-drive']) {
        expect(row.query(By.css(button)).nativeElement.disabled).toBe(true)
      }
      expect(row.query(By.css('.toggle-active')).nativeElement.disabled).toBe(
        true
      )
      const account = fixture.debugElement.query(By.css('.accounts li'))
      expect(account.query(By.css('.account-removing'))).not.toBeNull()
      expect(account.query(By.css('.reauth'))).toBeNull()

      listDrives.mockReturnValue(throwError(() => new Error('502')))
      jest.advanceTimersByTime(REMOVAL_REFRESH_MS)
      expect(component.drives()).toHaveLength(2)
      listDrives.mockReturnValue(of([drives[1]]))
      listAccounts.mockReturnValue(of([]))
      jest.advanceTimersByTime(REMOVAL_REFRESH_MS)
      expect(component.drives()).toEqual([drives[1]])
      expect(component.accounts()).toEqual([])
      jest.advanceTimersByTime(3 * REMOVAL_REFRESH_MS)
      expect(listDrives).toHaveBeenCalledTimes(3)
    } finally {
      jest.useRealTimers()
    }
  })

  it('shows the progress of splitting documents and its result', () => {
    jest.useFakeTimers()
    try {
      const status = service.status as jest.Mock
      const splitting = {
        total: 12,
        done: 5,
        skipped: 0,
        started_at: '2026-12-24T10:00:00Z',
        finished_at: null,
      }
      status.mockReturnValue(of({ enabled: true, drives: [], splitting }))
      create()
      const find = (css: string) => fixture.debugElement.query(By.css(css))
      expect(find('.split-running').nativeElement.textContent).toContain(
        '5 of 12'
      )

      status.mockReturnValue(throwError(() => new Error('502')))
      jest.advanceTimersByTime(REMOVAL_REFRESH_MS)
      expect(component.splitRunning()).toBe(true)

      const finished_at = '2026-12-24T10:05:00Z'
      status.mockReturnValue(
        of({
          enabled: true,
          drives: [],
          splitting: { ...splitting, done: 11, skipped: 1, finished_at },
        })
      )
      jest.advanceTimersByTime(REMOVAL_REFRESH_MS)
      fixture.detectChanges()
      expect(find('.split-running')).toBeNull()
      expect(find('.split-done').nativeElement.textContent).toContain('11')
      expect(find('.split-skipped').nativeElement.textContent).toContain('1')
      const calls = status.mock.calls.length
      jest.advanceTimersByTime(3 * REMOVAL_REFRESH_MS)
      expect(status).toHaveBeenCalledTimes(calls)
    } finally {
      jest.useRealTimers()
    }
  })

  it('shows nothing about splitting without a run', () => {
    create()
    expect(fixture.debugElement.query(By.css('.split-done'))).toBeNull()
    expect(fixture.debugElement.query(By.css('.split-running'))).toBeNull()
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

  describe('backlog', () => {
    const backlog = (overrides = {}) => ({
      pending: 0,
      processing: 0,
      failed: 0,
      done_last_hour: 0,
      eta_seconds: null,
      ...overrides,
    })
    const withBacklog = (b0: object, b1: object): SourceDrive[] => [
      { ...drives[0], backlog: backlog(b0) },
      { ...drives[1], backlog: backlog(b1) },
    ]

    afterEach(() => jest.useRealTimers())

    it('shows progress and failed files only when there are any', () => {
      ;(service.listDrives as jest.Mock).mockReturnValue(
        of(
          withBacklog(
            { pending: 120, processing: 2, eta_seconds: 3 * 3600 },
            {}
          )
        )
      )
      create()
      const els = fixture.debugElement.queryAll(By.css('.drive'))
      const first = els[0].query(By.css('.drive-backlog')).nativeElement
      expect(first.textContent).toContain('120 waiting, 2 in progress')
      expect(first.textContent).toContain('about 3 h left')
      expect(els[0].query(By.css('.show-problems'))).toBeNull()
      expect(els[1].query(By.css('.drive-backlog'))).toBeNull()
    })

    it('links to the problems and refreshes when the dialog closes', () => {
      ;(service.listDrives as jest.Mock).mockReturnValue(
        of(withBacklog({ failed: 4 }, { failed: 1 }))
      )
      create()
      const links = fixture.debugElement.queryAll(By.css('.show-problems'))
      expect(links.map((l) => l.nativeElement.textContent.trim())).toEqual([
        '4 problems',
        '1 problem',
      ])
      expect(fixture.debugElement.query(By.css('.backlog-progress'))).toBeNull()
      const hidden = new Subject<void>()
      const drive = { set: jest.fn() }
      const open = jest
        .spyOn(TestBed.inject(NgbModal), 'open')
        .mockReturnValue({ componentInstance: { drive }, hidden } as any)
      links[0].nativeElement.click()
      expect(open).toHaveBeenCalledWith(
        ProblemsDialogComponent,
        expect.anything()
      )
      expect(drive.set).toHaveBeenCalledWith(component.drives()[0])
      expect(service.listDrives).toHaveBeenCalledTimes(1)
      hidden.next()
      expect(service.listDrives).toHaveBeenCalledTimes(2)
    })

    it('opens the search for photos', () => {
      create()
      const hidden = new Subject<void>()
      const open = jest
        .spyOn(TestBed.inject(NgbModal), 'open')
        .mockReturnValue({ hidden } as any)
      const calls = (service.listDrives as jest.Mock).mock.calls.length
      fixture.debugElement.query(By.css('.find-photos')).nativeElement.click()
      expect(open).toHaveBeenCalledWith(
        PhotoSearchDialogComponent,
        expect.anything()
      )
      hidden.next()
      expect(service.listDrives).toHaveBeenCalledTimes(calls + 1)
    })

    it('refreshes the drives only while a backlog is running', () => {
      jest.useFakeTimers()
      const list = service.listDrives as jest.Mock
      list.mockReturnValue(of(withBacklog({ pending: 5 }, {})))
      create()
      expect(component.backlogRunning()).toBe(true)
      jest.advanceTimersByTime(BACKLOG_REFRESH_MS)
      expect(list).toHaveBeenCalledTimes(2)
      // backlog done: no more polling
      list.mockReturnValue(of(withBacklog({}, { failed: 1 })))
      jest.advanceTimersByTime(BACKLOG_REFRESH_MS)
      expect(list).toHaveBeenCalledTimes(3)
      expect(component.backlogRunning()).toBe(false)
      jest.advanceTimersByTime(BACKLOG_REFRESH_MS * 3)
      expect(list).toHaveBeenCalledTimes(3)
      // quiet: errors of background refreshes are not shown
      list.mockReturnValue(throwError(() => new Error('500')))
      const error = jest.spyOn(toast, 'showError')
      component.refreshDrives()
      expect(error).not.toHaveBeenCalled()
      fixture.destroy()
    })

    it('tells a standstill and waiting from a missing estimate', () => {
      ;(service.listDrives as jest.Mock).mockReturnValue(
        of(
          withBacklog(
            { pending: 3, processing: 4, stalled_seconds: 5100 },
            { pending: 30, waiting: true }
          )
        )
      )
      create()
      const [stalled, waiting] = fixture.debugElement
        .queryAll(By.css('.backlog-eta'))
        .map((el) => el.nativeElement)
      expect(stalled.textContent).toContain('no file finished for 1 h')
      expect(stalled.classList).toContain('text-warning')
      expect(waiting.textContent).toContain('waiting for other sources')
      expect(waiting.classList).toContain('text-muted')
      expect(
        component.backlogText(backlog({ stalled_seconds: 50 * 3600 }))
      ).toBe('no file finished for 2 days')
      expect(component.backlogText(backlog())).toBe('estimating time left')
    })

    it('tells why files wait for another source', () => {
      ;(service.listDrives as jest.Mock).mockReturnValue(
        of(
          withBacklog(
            { pending: 2, held: 2, held_for: ['Laptop', 'NAS'] },
            { pending: 5, held: 1, held_for: [] }
          )
        )
      )
      create()
      const [first, second] = fixture.debugElement.queryAll(
        By.css('.drive-backlog')
      )
      expect(first.query(By.css('.backlog-progress'))).toBeNull()
      expect(
        first.query(By.css('.backlog-held')).nativeElement.textContent
      ).toContain(
        'moved from Laptop, NAS, waiting for that source up to 24 h: 2'
      )
      expect(second.nativeElement.textContent).toContain('4 waiting')
      expect(
        second.query(By.css('.backlog-held')).nativeElement.textContent
      ).toContain('from a source that cannot be reached')
      // still refreshed: they go on once the source is back
      expect(component.backlogRunning()).toBe(true)
    })

    it('formats the time left', () => {
      create()
      expect(component.etaText(null)).toBe('estimating time left')
      expect(component.etaText(30)).toBe('less than a minute left')
      expect(component.etaText(25 * 60)).toBe('about 25 min left')
      expect(component.etaText(3 * 3600 + 600)).toBe('about 3 h left')
      expect(component.etaText(5 * 86400)).toBe('about 5 days left')
      expect(component.hasBacklog(undefined)).toBe(false)
      expect(component.backlogActive(undefined)).toBe(false)
    })
  })
})
