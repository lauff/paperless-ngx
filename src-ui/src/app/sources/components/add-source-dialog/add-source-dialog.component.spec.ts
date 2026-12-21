import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { SourceAccount, SourceAdapterType } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { AddSourceDialogComponent } from './add-source-dialog.component'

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
const oneDriveAccount: SourceAccount = {
  id: 5,
  adapter_type: 'onedrive',
  adapter_name: 'OneDrive',
  name: 'Business',
  kind: 'business',
  status: 'ok',
}

describe('AddSourceDialogComponent', () => {
  let fixture: ComponentFixture<AddSourceDialogComponent>
  let component: AddSourceDialogComponent
  let service: SourcesService
  let activeModal: NgbActiveModal

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [AddSourceDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    activeModal = TestBed.inject(NgbActiveModal)
    jest
      .spyOn(service, 'defaultRules')
      .mockReturnValue(
        of([{ kind: 'include', expression: '*.pdf', comment: 'PDF' }])
      )
    jest.spyOn(service, 'preview').mockReturnValue(of(null))
    fixture = TestBed.createComponent(AddSourceDialogComponent)
    component = fixture.componentInstance
    component.adapters.set(adapters)
  })

  it('starts with the default rules and preselects a single account', () => {
    component.accounts.set([oneDriveAccount])
    jest.spyOn(service, 'availableDrives').mockReturnValue(of([]))
    // local has no account yet, so nothing is preselected
    fixture.detectChanges()
    expect(component.rules()).toEqual([
      { kind: 'include', expression: '*.pdf', comment: 'PDF' },
    ])
    expect(component.account()).toBeNull()
    expect(component.newAccountTypes().map((a) => a.type_key)).toEqual([
      'local',
    ])
  })

  it('labels accounts by their sign-in name', () => {
    component.accounts.set([
      { ...oneDriveAccount, username: 'm@example.test' },
      { ...oneDriveAccount, id: 6, username: 'other@example.test' },
    ])
    jest.spyOn(service, 'availableDrives').mockReturnValue(of([]))
    fixture.detectChanges()
    const options = Array.from(
      fixture.nativeElement.querySelectorAll(
        'option'
      ) as NodeListOf<HTMLOptionElement>
    ).map((o) => o.textContent.trim())
    expect(options).toContain('m@example.test (OneDrive)')
    expect(options).toContain('other@example.test (OneDrive)')
  })

  it('preselects the only usable account', () => {
    component.accounts.set([
      { ...oneDriveAccount },
      {
        id: 6,
        adapter_type: 'local',
        name: 'Server',
        kind: 'other',
        status: 'ok',
      },
      {
        id: 7,
        adapter_type: 'onedrive',
        name: 'Old',
        kind: 'personal',
        status: 'reauth_required',
      },
    ])
    component.adapters.set([adapters[0]])
    jest.spyOn(service, 'availableDrives').mockReturnValue(of([]))
    // two usable accounts: no preselection
    fixture.detectChanges()
    expect(component.account()).toBeNull()
  })

  it('adds a local folder, creating the local account on the fly', () => {
    component.accounts.set([])
    fixture.detectChanges()
    jest.spyOn(service, 'createAccount').mockReturnValue(
      of({
        id: 9,
        adapter_type: 'local',
        name: 'Local folder',
        kind: 'other',
      })
    )
    component.chooseAccount('new:local')
    expect(service.createAccount).toHaveBeenCalledWith({
      adapter_type: 'local',
      name: 'Local folder',
      kind: 'other',
    })
    expect(component.account().id).toBe(9)
    expect(component.accountChoice()).toBe('9')
    expect(component.interactive()).toBe(false)
    expect(component.target()).toBeNull()

    component.localPathChanged('relative/path')
    expect(component.target()).toBeNull() // must be absolute
    component.localPathChanged('/mnt/docs/Archive/')
    expect(component.name()).toBe('Archive')
    component.localPathChanged('/mnt/docs/Tax')
    expect(component.name()).toBe('Tax') // still auto-named
    component.name.set('My tax files')
    component.localPathChanged('/mnt/docs/Taxes')
    expect(component.name()).toBe('My tax files') // user name kept
    expect(component.target()).toEqual({
      account: 9,
      kind: 'local',
      external_id: '/mnt/docs/Taxes',
      root_path: '/',
      case_sensitive: false,
    })
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('pngx-sources-rules-editor'))
    ).not.toBeNull()

    const saved = {
      id: 1,
      account: 9,
      kind: 'local',
      external_id: '/mnt/docs/Taxes',
      root_path: '/',
      name: 'My tax files',
    }
    jest.spyOn(service, 'createDrive').mockReturnValue(of(saved))
    const closeSpy = jest.spyOn(activeModal, 'close')
    const emitted = []
    component.succeeded.subscribe((d) => emitted.push(d))
    component.rules.set([
      { kind: 'include', expression: '*.pdf' },
      { kind: 'exclude', expression: ' ' },
    ])
    fixture.detectChanges()
    fixture.debugElement.query(By.css('.save-source')).nativeElement.click()
    expect(service.createDrive).toHaveBeenCalledWith({
      account: 9,
      kind: 'local',
      external_id: '/mnt/docs/Taxes',
      root_path: '/',
      name: 'My tax files',
      web_url: '',
      case_sensitive: false,
      rules: [{ kind: 'include', expression: '*.pdf' }],
    })
    expect(emitted).toEqual([saved])
    expect(closeSpy).toHaveBeenCalledWith(saved)
  })

  it('reports an error when the local account cannot be created', () => {
    fixture.detectChanges()
    jest.spyOn(service, 'createAccount').mockReturnValue(
      throwError(() => ({
        error: { adapter_type: ['Unknown source type.'] },
      }))
    )
    component.chooseAccount('new:local')
    expect(component.error()).toContain('Unknown source type.')
    component.chooseAccount('new:unknown')
    expect(service.createAccount).toHaveBeenCalledTimes(1)
  })

  it('selects a drive and folder of an account with sign-in', () => {
    component.accounts.set([oneDriveAccount])
    fixture.detectChanges()
    const drives = [
      {
        external_id: 'b!1',
        name: 'OneDrive',
        kind: 'onedrive',
        web_url: 'https://od',
        site_name: '',
      },
      {
        external_id: 'b!2',
        name: 'Documents',
        kind: 'sharepoint',
        web_url: '',
        site_name: 'Team',
      },
    ]
    jest.spyOn(service, 'availableDrives').mockReturnValue(of(drives))
    jest
      .spyOn(service, 'folders')
      .mockImplementation((_a, _d, path) =>
        of([{ name: 'Sub', path: `${path === '/' ? '' : path}/Sub` }])
      )
    component.chooseAccount('5')
    expect(component.interactive()).toBe(true)
    expect(service.availableDrives).toHaveBeenCalledWith(5, null)
    fixture.detectChanges()
    expect(
      fixture.debugElement.queryAll(By.css('.available-drives button'))
    ).toHaveLength(2)

    component.driveSearch.set(' team ')
    component.loadDrives()
    expect(service.availableDrives).toHaveBeenLastCalledWith(5, 'team')

    component.selectDrive(drives[1])
    expect(component.name()).toBe('Documents')
    expect(service.folders).toHaveBeenCalledWith(5, 'b!2', '/')
    component.openFolder('/Finance')
    component.openFolder('/Finance/2024')
    expect(component.parentFolder()).toBe('/Finance')
    component.openFolder(component.parentFolder())
    expect(component.folderPath()).toBe('/Finance')
    expect(component.parentFolder()).toBe('/')
    expect(component.target()).toEqual({
      account: 5,
      kind: 'sharepoint',
      external_id: 'b!2',
      root_path: '/Finance',
      case_sensitive: false,
    })
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.current-folder')).nativeElement
        .textContent
    ).toBe('/Finance')
  })

  it('shows drive discovery errors', () => {
    component.accounts.set([oneDriveAccount])
    fixture.detectChanges()
    jest
      .spyOn(service, 'availableDrives')
      .mockReturnValue(
        throwError(() => ({ error: { code: 'reauth_required' } }))
      )
    component.chooseAccount('5')
    expect(component.error()).toContain('signed in again')
    expect(component.loadingDrives()).toBe(false)
    jest.spyOn(service, 'folders').mockReturnValue(
      throwError(() => ({
        error: { detail: 'Graph down', code: 'source_unavailable' },
      }))
    )
    component.selectDrive({
      external_id: 'b!1',
      name: 'X',
      kind: 'onedrive',
      web_url: '',
      site_name: '',
    })
    expect(component.error()).toBe('Graph down')
    expect(component.loadingFolders()).toBe(false)
  })

  it('maps rule errors from saving back to the rows', () => {
    component.accounts.set([
      { id: 6, adapter_type: 'local', name: 'S', kind: 'other' },
    ])
    fixture.detectChanges()
    component.chooseAccount('6')
    component.localPathChanged('/mnt/x')
    component.rules.set([
      { kind: 'include', expression: '' },
      { kind: 'include', expression: '[x' },
    ])
    jest
      .spyOn(service, 'createDrive')
      .mockReturnValue(
        throwError(() => ({ error: { rules: [{ expression: ['Unclosed'] }] } }))
      )
    component.save()
    expect(component.ruleErrors()).toEqual([{}, { expression: ['Unclosed'] }])
    expect(component.error()).toContain('invalid')
    expect(component.saving()).toBe(false)
  })

  it('shows generic save errors', () => {
    component.accounts.set([
      { id: 6, adapter_type: 'local', name: 'S', kind: 'other' },
    ])
    fixture.detectChanges()
    component.chooseAccount('6')
    component.localPathChanged('/mnt/x')
    const spy = jest.spyOn(service, 'createDrive')
    spy.mockReturnValue(
      throwError(() => ({
        error: { non_field_errors: ['This folder is already a source.'] },
      }))
    )
    component.save()
    expect(component.error()).toBe('This folder is already a source.')
    spy.mockReturnValue(throwError(() => ({ error: {} })))
    component.save()
    expect(component.error()).toContain('could not be saved')
  })

  it('shows the name errors of the server', () => {
    component.accounts.set([
      { id: 6, adapter_type: 'local', name: 'S', kind: 'other' },
    ])
    fixture.detectChanges()
    component.chooseAccount('6')
    component.localPathChanged('/mnt/x')
    const spy = jest.spyOn(service, 'createDrive')
    spy.mockReturnValue(
      throwError(() => ({
        error: { name: ['A source with this name already exists.'] },
      }))
    )
    component.save()
    expect(component.error()).toBe('A source with this name already exists.')
    spy.mockReturnValue(
      throwError(() => ({ error: { name: 'This field may not be blank.' } }))
    )
    component.save()
    expect(component.error()).toBe('This field may not be blank.')
  })

  it('does not save without target or name', () => {
    fixture.detectChanges()
    const spy = jest.spyOn(service, 'createDrive')
    component.save()
    expect(component.canSave()).toBe(false)
    expect(spy).not.toHaveBeenCalled()
  })
})
