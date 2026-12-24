import { DatePipe } from '@angular/common'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { Subject, of, throwError } from 'rxjs'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { ToastService } from 'src/app/services/toast.service'
import { SourceDrive } from '../../data/sources'
import { AgentDevice, AgentShare } from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { EnableShareDialogComponent } from '../enable-share-dialog/enable-share-dialog.component'
import { PairWindowsPcDialogComponent } from '../pair-windows-pc-dialog/pair-windows-pc-dialog.component'
import { RemoveSourceDialogComponent } from '../remove-source-dialog/remove-source-dialog.component'
import {
  DEVICES_REFRESH_MS,
  DEVICE_REMOVAL_REFRESH_MS,
  WindowsAgentsComponent,
} from './windows-agents.component'

function share(overrides: Partial<AgentShare> = {}): AgentShare {
  return {
    id: 20,
    device: 1,
    share_id: 's-1',
    name: 'Documents',
    native_root: 'D:\\Documents',
    file_system: 'NTFS',
    uploads_allowed: false,
    mode: 'read_only',
    state: 'pending',
    present: true,
    drive: null,
    drive_name: null,
    drive_active: null,
    first_seen: '2026-12-20T10:00:00Z',
    last_reported: '2026-12-20T10:00:00Z',
    ...overrides,
  }
}

function device(overrides: Partial<AgentDevice> = {}): AgentDevice {
  return {
    id: 1,
    account: 5,
    owner: 1,
    name: 'Office PC',
    device_id: 'dev-1',
    hostname: 'OFFICE',
    os: 'Windows 11',
    agent_version: '1.0.0',
    protocol_version: 1,
    update_required: false,
    status: 'online',
    online: true,
    paused: false,
    last_seen: '2026-12-20T10:00:00Z',
    connected_since: '2026-12-20T09:00:00Z',
    stats: {},
    revoked: null,
    created: '2026-12-20T08:00:00Z',
    shares: [
      share(),
      share({
        id: 21,
        name: 'Scans',
        native_root: 'D:\\Scans',
        state: 'enabled',
        uploads_allowed: true,
        mode: 'upload_only',
        drive: 30,
        drive_name: 'Scans (Office PC)',
        drive_active: true,
      }),
      share({ id: 22, name: 'Old', state: 'disabled', present: false }),
    ],
    ...overrides,
  }
}

const newDrive: SourceDrive = {
  id: 31,
  account: 5,
  kind: 'other',
  external_id: 's-1',
  root_path: '/',
  name: 'Documents',
}

describe('WindowsAgentsComponent', () => {
  let fixture: ComponentFixture<WindowsAgentsComponent>
  let component: WindowsAgentsComponent
  let agentService: WindowsAgentService
  let sourcesService: SourcesService
  let toast: ToastService
  let modalService: NgbModal
  let modal: NgbModalRef

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [WindowsAgentsComponent],
      providers: [
        DatePipe,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    agentService = TestBed.inject(WindowsAgentService)
    sourcesService = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    modalService = TestBed.inject(NgbModal)
    modalService.activeInstances.subscribe((m) => (modal = m[m.length - 1]))
    jest.spyOn(agentService, 'listDevices').mockReturnValue(of([device()]))
  })

  afterEach(() => {
    modalService.dismissAll()
    jest.useRealTimers()
  })

  function create() {
    fixture = TestBed.createComponent(WindowsAgentsComponent)
    component = fixture.componentInstance
    fixture.detectChanges()
  }

  function shareEls() {
    return fixture.debugElement.queryAll(By.css('.share'))
  }

  it('lists devices with status and their shares', () => {
    create()
    const el = fixture.debugElement.query(By.css('.device')).nativeElement
    expect(el.textContent).toContain('Office PC')
    expect(el.textContent).toContain('OFFICE')
    expect(el.textContent).toContain('Agent 1.0.0')
    expect(el.textContent).toContain('connected since')
    const status = fixture.debugElement.query(By.css('.device-status'))
    expect(status.nativeElement.textContent).toContain('Online')
    expect(status.nativeElement.className).toContain('text-bg-success')
    const shares = shareEls()
    expect(shares).toHaveLength(3)
    expect(shares[0].nativeElement.textContent).toContain('D:\\Documents')
    expect(shares[0].nativeElement.textContent).toContain('New')
    expect(shares[0].query(By.css('.enable-share'))).not.toBeNull()
    expect(
      shares[0].query(By.css('.share-mode')).nativeElement.textContent
    ).toBe('Read Only')
    // uploads allowed is read-only: a badge, no control
    expect(
      shares[1].query(By.css('.share-mode')).nativeElement.textContent
    ).toBe('Upload Only')
    expect(shares[1].query(By.css('input'))).toBeNull()
    expect(shares[1].nativeElement.textContent).toContain('Indexed')
    expect(shares[1].nativeElement.textContent).toContain('Scans (Office PC)')
    expect(shares[1].query(By.css('.disable-share'))).not.toBeNull()
    // a folder the PC no longer shares cannot be enabled
    expect(shares[2].query(By.css('.share-missing'))).not.toBeNull()
    expect(shares[2].query(By.css('.enable-share'))).toBeNull()
  })

  it('shows offline, update-required and revoked devices', () => {
    ;(agentService.listDevices as jest.Mock).mockReturnValue(
      of([
        device({ id: 1, status: 'offline', online: false }),
        device({ id: 2, status: 'update_required', update_required: true }),
        device({
          id: 3,
          status: 'revoked',
          revoked: '2026-12-20T11:00:00Z',
          shares: [share({ id: 40 })],
        }),
        device({ id: 4, status: 'paused', last_seen: null, shares: [] }),
        device({
          id: 5,
          status: 'offline',
          last_seen: null,
          agent_version: '',
          hostname: '',
        }),
      ])
    )
    create()
    const devices = fixture.debugElement.queryAll(By.css('.device'))
    expect(devices[0].nativeElement.textContent).toContain('Offline')
    expect(devices[0].nativeElement.textContent).toContain('last seen')
    expect(devices[1].query(By.css('.device-update'))).not.toBeNull()
    expect(devices[1].nativeElement.textContent).toContain('Update required')
    expect(devices[2].nativeElement.textContent).toContain('Pairing revoked')
    expect(devices[2].query(By.css('.revoke'))).toBeNull()
    expect(devices[2].query(By.css('.enable-share'))).toBeNull()
    expect(devices[3].nativeElement.textContent).toContain('Paused')
    expect(devices[3].query(By.css('.no-shares'))).not.toBeNull()
    expect(devices[4].nativeElement.textContent).toContain('not connected yet')
    expect(component.statusClass('paused')).toBe('text-bg-info')
    expect(component.statusClass('update_required')).toBe('text-bg-warning')
    expect(component.statusClass('revoked')).toBe('text-bg-danger')
    expect(component.statusClass('offline')).toBe('text-bg-secondary')
  })

  it('shows an empty state', () => {
    ;(agentService.listDevices as jest.Mock).mockReturnValue(of([]))
    create()
    expect(fixture.debugElement.query(By.css('.no-devices'))).not.toBeNull()
  })

  it('reports load errors, but not on background refreshes', () => {
    jest.useFakeTimers()
    ;(agentService.listDevices as jest.Mock).mockReturnValue(
      throwError(() => new Error('500'))
    )
    const error = jest.spyOn(toast, 'showError')
    create()
    expect(error).toHaveBeenCalledTimes(1)
    jest.advanceTimersByTime(DEVICES_REFRESH_MS)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
    expect(error).toHaveBeenCalledTimes(1)
  })

  it('refreshes the status periodically, but not while renaming', () => {
    jest.useFakeTimers()
    create()
    jest.advanceTimersByTime(DEVICES_REFRESH_MS)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
    component.startRename(component.devices()[0])
    jest.advanceTimersByTime(DEVICES_REFRESH_MS)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
    fixture.destroy()
    jest.advanceTimersByTime(DEVICES_REFRESH_MS)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
  })

  it('opens the pairing dialog and reloads after pairing', () => {
    create()
    jest
      .spyOn(agentService, 'createPairingCode')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.debugElement.query(By.css('.pair-pc')).nativeElement.click()
    const dialog = modal.componentInstance as PairWindowsPcDialogComponent
    expect(dialog).toBeInstanceOf(PairWindowsPcDialogComponent)
    dialog.paired.emit(9)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
    modal.close()
    expect(agentService.listDevices).toHaveBeenCalledTimes(3)
  })

  it('enables a new share after choosing its rules in a dialog', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    jest.spyOn(sourcesService, 'defaultRules').mockReturnValue(of([]))
    const enable = jest.spyOn(agentService, 'enableShare')
    const info = jest.spyOn(toast, 'showInfo')
    shareEls()[0].query(By.css('.enable-share')).nativeElement.click()
    // nothing is enabled before the dialog is confirmed
    expect(enable).not.toHaveBeenCalled()
    const dialog = modal.componentInstance as EnableShareDialogComponent
    expect(dialog).toBeInstanceOf(EnableShareDialogComponent)
    expect(dialog.share()?.id).toBe(20)
    expect(dialog.device()?.id).toBe(1)
    modal.close(newDrive)
    expect(info).toHaveBeenCalledWith(expect.stringContaining('Documents'))
    expect(changed).toHaveBeenCalledTimes(1)
  })

  it('does nothing when the enable dialog is cancelled', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    jest.spyOn(sourcesService, 'defaultRules').mockReturnValue(of([]))
    shareEls()[0].query(By.css('.enable-share')).nativeElement.click()
    modal.dismiss()
    expect(changed).not.toHaveBeenCalled()
  })

  it('opens the rules of a share with a source', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    const drive = { ...newDrive, id: 30, name: 'Scans (Office PC)' }
    const get = jest
      .spyOn(sourcesService, 'getDrive')
      .mockReturnValue(of(drive))
    jest.spyOn(sourcesService, 'getRules').mockReturnValue(of([]))
    jest
      .spyOn(sourcesService, 'listIgnored')
      .mockReturnValue(
        of({ count: 0, next: null, previous: null, results: [] })
      )
    // only shares with a source have rules
    expect(shareEls()[0].query(By.css('.edit-share-rules'))).toBeNull()
    shareEls()[1].query(By.css('.edit-share-rules')).nativeElement.click()
    expect(get).toHaveBeenCalledWith(30)
    const dialog = modal.componentInstance as DriveRulesDialogComponent
    expect(dialog).toBeInstanceOf(DriveRulesDialogComponent)
    expect(dialog.drive()).toEqual(drive)
    modal.close()
    expect(changed).toHaveBeenCalledTimes(1)
  })

  it('reports rules that cannot be loaded', () => {
    create()
    jest
      .spyOn(sourcesService, 'getDrive')
      .mockReturnValue(throwError(() => new Error('404')))
    const error = jest.spyOn(toast, 'showError')
    component.editRules(component.devices()[0].shares[1])
    expect(error).toHaveBeenCalled()
    component.editRules(component.devices()[0].shares[0])
    expect(sourcesService.getDrive).toHaveBeenCalledTimes(1)
  })

  it('re-enables a share with an existing source without the rules dialog', () => {
    ;(agentService.listDevices as jest.Mock).mockReturnValue(
      of([device({ shares: [share({ state: 'disabled', drive: 30 })] })])
    )
    create()
    jest
      .spyOn(agentService, 'enableShare')
      .mockReturnValue(of({ ...newDrive, id: 30 }))
    const open = jest.spyOn(modalService, 'open')
    shareEls()[0].query(By.css('.enable-share')).nativeElement.click()
    expect(open).not.toHaveBeenCalled()
  })

  it('explains why re-enabling failed', () => {
    ;(agentService.listDevices as jest.Mock).mockReturnValue(
      of([device({ shares: [share({ state: 'disabled', drive: 30 })] })])
    )
    create()
    const error = jest.spyOn(toast, 'showError')
    const enable = jest.spyOn(agentService, 'enableShare')
    for (const [code, text] of [
      ['share_missing', 'no longer shares'],
      ['revoked', 'revoked'],
      ['other', 'could not be enabled'],
    ]) {
      enable.mockReturnValueOnce(throwError(() => ({ error: { code } })))
      component.enable(component.devices()[0], component.devices()[0].shares[0])
      expect(error).toHaveBeenLastCalledWith(
        expect.stringContaining(text),
        expect.anything()
      )
    }
    expect(component.isBusy('share-20')).toBe(false)
  })

  it('disables a share', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    const disable = jest
      .spyOn(agentService, 'disableShare')
      .mockReturnValue(of(share({ id: 21, state: 'disabled' })))
    shareEls()[1].query(By.css('.disable-share')).nativeElement.click()
    expect(disable).toHaveBeenCalledWith(21)
    expect(changed).toHaveBeenCalled()
    disable.mockReturnValue(throwError(() => new Error('500')))
    const error = jest.spyOn(toast, 'showError')
    component.disable(component.devices()[0].shares[1])
    expect(error).toHaveBeenCalled()
  })

  it('keeps the button disabled while the request runs', () => {
    ;(agentService.listDevices as jest.Mock).mockReturnValue(
      of([device({ shares: [share({ state: 'disabled', drive: 30 })] })])
    )
    create()
    const response = new Subject<SourceDrive>()
    jest.spyOn(agentService, 'enableShare').mockReturnValue(response)
    const button = shareEls()[0].query(By.css('.enable-share'))
    button.nativeElement.click()
    fixture.detectChanges()
    expect(button.nativeElement.disabled).toBe(true)
    response.next(newDrive)
    response.complete()
    expect(component.isBusy('share-20')).toBe(false)
  })

  it('renames a device', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    const rename = jest
      .spyOn(agentService, 'renameDevice')
      .mockReturnValue(of(device({ name: 'Home PC' })))
    fixture.debugElement.query(By.css('.rename')).nativeElement.click()
    fixture.detectChanges()
    expect(component.editName).toBe('Office PC')
    component.editName = '  Home PC '
    fixture.debugElement.query(By.css('.save-rename')).nativeElement.click()
    expect(rename).toHaveBeenCalledWith(1, 'Home PC')
    expect(component.editing()).toBeNull()
    expect(changed).toHaveBeenCalled()
  })

  it('does not save an empty or unchanged name, and can cancel', () => {
    create()
    const rename = jest.spyOn(agentService, 'renameDevice')
    const dev = component.devices()[0]
    component.startRename(dev)
    component.editName = '   '
    component.saveRename(dev)
    component.startRename(dev)
    component.saveRename(dev)
    expect(rename).not.toHaveBeenCalled()
    component.startRename(dev)
    fixture.detectChanges()
    fixture.debugElement.query(By.css('.cancel-rename')).nativeElement.click()
    expect(component.editing()).toBeNull()
  })

  it('keeps the name editor open when renaming fails', () => {
    create()
    jest
      .spyOn(agentService, 'renameDevice')
      .mockReturnValue(throwError(() => new Error('400')))
    const error = jest.spyOn(toast, 'showError')
    const dev = component.devices()[0]
    component.startRename(dev)
    component.editName = 'X'
    component.saveRename(dev)
    expect(error).toHaveBeenCalled()
    expect(component.editing()).toBe(1)
  })

  it('revokes a device after confirmation', () => {
    create()
    const revoke = jest
      .spyOn(agentService, 'revokeDevice')
      .mockReturnValue(of(device({ status: 'revoked' })))
    fixture.debugElement.query(By.css('.revoke')).nativeElement.click()
    expect(modal.componentInstance).toBeInstanceOf(ConfirmDialogComponent)
    expect(modal.componentInstance.messageBold).toContain('Office PC')
    expect(modal.componentInstance.message).toContain('stay in Paperless')
    modal.componentInstance.confirmClicked.emit()
    expect(revoke).toHaveBeenCalledWith(1)
    expect(agentService.listDevices).toHaveBeenCalledTimes(2)
  })

  it('keeps the revoke dialog open on errors', () => {
    create()
    jest
      .spyOn(agentService, 'revokeDevice')
      .mockReturnValue(throwError(() => new Error('500')))
    const error = jest.spyOn(toast, 'showError')
    fixture.debugElement.query(By.css('.revoke')).nativeElement.click()
    const dialog = modal.componentInstance
    dialog.confirmClicked.emit()
    expect(error).toHaveBeenCalled()
    expect(dialog.buttonsEnabled()).toBe(true)
  })

  it('shows the owner and opens the permissions of the PC', () => {
    jest
      .spyOn(agentService, 'listDevices')
      .mockReturnValue(
        of([device({ owner_name: 'markus', permissions_confirmed: true })])
      )
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    expect(fixture.nativeElement.textContent).toContain('Owner: markus')
    fixture.debugElement
      .query(By.css('.device-permissions'))
      .nativeElement.click()
    expect(modal.componentInstance.target()).toEqual({
      type: 'account',
      id: 5,
      name: 'Office PC',
    })
    modal.componentInstance.saved.emit()
    expect(changed).toHaveBeenCalled()
  })

  it('removes a device with its sources through the dialog', () => {
    create()
    const changed = jest.fn()
    component.changed.subscribe(changed)
    const remove = jest
      .spyOn(sourcesService, 'remove')
      .mockReturnValue(of(null))
    fixture.debugElement.query(By.css('.remove-device')).nativeElement.click()
    const dialog: RemoveSourceDialogComponent = modal.componentInstance
    expect(dialog).toBeInstanceOf(RemoveSourceDialogComponent)
    dialog.deleteDocuments.set(true)
    dialog.confirm()
    expect(remove).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'account', id: 5 }),
      true
    )
    expect(changed).toHaveBeenCalled()
  })

  it('refreshes a device that is being removed until it is gone', () => {
    jest.useFakeTimers()
    try {
      const list = jest
        .spyOn(agentService, 'listDevices')
        .mockReturnValue(of([device({ removing: true })]))
      create()
      expect(
        fixture.debugElement.query(By.css('.device-removing'))
      ).not.toBeNull()
      expect(fixture.debugElement.query(By.css('.revoke'))).toBeNull()
      expect(fixture.debugElement.query(By.css('.enable-share'))).toBeNull()
      list.mockReturnValue(of([]))
      jest.advanceTimersByTime(DEVICE_REMOVAL_REFRESH_MS)
      expect(component.devices()).toEqual([])
      jest.advanceTimersByTime(2 * DEVICE_REMOVAL_REFRESH_MS)
      expect(list).toHaveBeenCalledTimes(2)
    } finally {
      jest.useRealTimers()
    }
  })
})
