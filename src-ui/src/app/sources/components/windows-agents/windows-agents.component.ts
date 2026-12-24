import {
  Component,
  DestroyRef,
  EventEmitter,
  OnInit,
  Output,
  inject,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import { FormsModule } from '@angular/forms'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { Observable, interval } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { ToastService } from 'src/app/services/toast.service'
import { modeLabel } from '../../data/storage-location'
import {
  AgentDevice,
  AgentDeviceStatus,
  AgentShare,
} from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { EnableShareDialogComponent } from '../enable-share-dialog/enable-share-dialog.component'
import { PairWindowsPcDialogComponent } from '../pair-windows-pc-dialog/pair-windows-pc-dialog.component'
import { RemoveSourceDialogComponent } from '../remove-source-dialog/remove-source-dialog.component'
import { SourceOwnerComponent } from '../source-owner/source-owner.component'
import { openPermissionsDialog } from '../source-permissions-dialog/open-permissions-dialog'

/** How often the device list refreshes its online status. */
export const DEVICES_REFRESH_MS = 30000

/** How often it refreshes while a PC is being removed with its documents. */
export const DEVICE_REMOVAL_REFRESH_MS = 5000

/**
 * Paired Windows PCs with their status and shared folders: pair new PCs,
 * rename, revoke or remove them, and enable or disable their folders.
 */
@Component({
  selector: 'pngx-sources-windows-agents',
  templateUrl: './windows-agents.component.html',
  imports: [
    FormsModule,
    BootstrapIconComponent,
    CustomDatePipe,
    SourceOwnerComponent,
  ],
})
export class WindowsAgentsComponent implements OnInit {
  private readonly agentService = inject(WindowsAgentService)
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)
  private readonly destroyRef = inject(DestroyRef)

  /** Sources were created, changed or removed: the page reloads them. */
  @Output() changed = new EventEmitter<void>()

  readonly modeLabel = modeLabel
  readonly loading = signal(true)
  readonly devices = signal<AgentDevice[]>([])
  readonly busy = signal<Set<string>>(new Set())
  readonly editing = signal<number | null>(null)
  editName = ''

  ngOnInit() {
    this.reload()
    interval(DEVICES_REFRESH_MS)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        if (!this.loading() && this.editing() === null) this.reload(true)
      })
    interval(DEVICE_REMOVAL_REFRESH_MS)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        if (
          !this.loading() &&
          this.editing() === null &&
          this.devices().some((d) => d.removing)
        )
          this.reload(true)
      })
  }

  reload(quiet: boolean = false) {
    this.loading.set(true)
    this.agentService.listDevices().subscribe({
      next: (devices) => {
        this.devices.set(devices)
        this.loading.set(false)
      },
      error: (e) => {
        this.loading.set(false)
        if (!quiet) {
          this.toastService.showError(
            $localize`:@@sources.agent.loadFailed:Windows PCs could not be loaded.`,
            e
          )
        }
      },
    })
  }

  // --- pairing ---

  pair() {
    const modal = this.modalService.open(PairWindowsPcDialogComponent, {
      backdrop: 'static',
    })
    const dialog: PairWindowsPcDialogComponent = modal.componentInstance
    dialog.paired.subscribe(() => this.reload())
    modal.closed.subscribe(() => this.reload())
  }

  // --- devices ---

  startRename(device: AgentDevice) {
    this.editName = device.name
    this.editing.set(device.id)
  }

  cancelRename() {
    this.editing.set(null)
  }

  saveRename(device: AgentDevice) {
    const name = this.editName.trim()
    if (!name || name === device.name) {
      this.editing.set(null)
      return
    }
    this.run(
      `device-${device.id}`,
      this.agentService.renameDevice(device.id, name),
      {
        next: () => {
          this.editing.set(null)
          this.reload()
          this.changed.emit()
        },
        error: (e) =>
          this.toastService.showError(
            $localize`:@@sources.page.updateFailed:Saving failed.`,
            e
          ),
      }
    )
  }

  revoke(device: AgentDevice) {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    modal.componentInstance.title = $localize`:@@sources.agent.revokeTitle:Revoke pairing`
    modal.componentInstance.messageBold = $localize`:@@sources.agent.revokeBold:Revoke the pairing of "${device.name}:name:"?`
    modal.componentInstance.message = $localize`:@@sources.agent.revokeMessage:The PC can no longer connect until it is paired again. Its sources and documents stay in Paperless.`
    modal.componentInstance.btnClass = 'btn-danger'
    modal.componentInstance.btnCaption = $localize`:@@sources.agent.revoke:Revoke`
    modal.componentInstance.confirmClicked.subscribe(() => {
      modal.componentInstance.buttonsEnabled.set(false)
      this.agentService.revokeDevice(device.id).subscribe({
        next: () => {
          modal.close()
          this.reload()
        },
        error: (e) => {
          modal.componentInstance.buttonsEnabled.set(true)
          this.toastService.showError(
            $localize`:@@sources.agent.revokeFailed:Revoking failed.`,
            e
          )
        },
      })
    })
  }

  /** The PC's account: applies to all its folders (#179). */
  editPermissions(device: AgentDevice) {
    openPermissionsDialog(
      this.modalService,
      { type: 'account', id: device.account, name: device.name },
      () => {
        this.reload()
        this.changed.emit()
      }
    )
  }

  remove(device: AgentDevice) {
    const modal = this.modalService.open(RemoveSourceDialogComponent, {
      backdrop: 'static',
    })
    const dialog: RemoveSourceDialogComponent = modal.componentInstance
    dialog.target.set({
      type: 'account',
      id: device.account,
      name: device.name,
    })
    dialog.title.set($localize`:@@sources.agent.removeTitle:Remove PC`)
    dialog.question.set(
      $localize`:@@sources.agent.removeBold:Remove "${device.name}:name:" and all its sources from Paperless?`
    )
    dialog.removed.subscribe(() => {
      this.reload()
      this.changed.emit()
    })
  }

  // --- shares ---

  canEnable(device: AgentDevice, share: AgentShare): boolean {
    return (
      !device.revoked &&
      !device.removing &&
      share.present &&
      share.state !== 'enabled'
    )
  }

  /**
   * A folder without a source opens the dialog to choose name and rules
   * first (#154); a folder that was indexed before keeps its rules.
   */
  enable(device: AgentDevice, share: AgentShare) {
    if (share.drive === null) {
      const modal = this.modalService.open(EnableShareDialogComponent, {
        backdrop: 'static',
        size: 'xl',
        scrollable: true,
      })
      const dialog: EnableShareDialogComponent = modal.componentInstance
      dialog.device.set(device)
      dialog.share.set(share)
      modal.closed.subscribe(() => this.enabled(share))
      return
    }
    this.run(`share-${share.id}`, this.agentService.enableShare(share.id), {
      next: () => this.enabled(share),
      error: (e) => {
        const message =
          e?.error?.code === 'share_missing'
            ? $localize`:@@sources.agent.shareMissing:The PC no longer shares this folder.`
            : e?.error?.code === 'revoked'
              ? $localize`:@@sources.agent.deviceRevoked:The pairing of this PC was revoked.`
              : $localize`:@@sources.agent.enableFailed:The folder could not be enabled.`
        this.toastService.showError(message, e)
        this.reload(true)
      },
    })
  }

  private enabled(share: AgentShare) {
    this.toastService.showInfo(
      $localize`:@@sources.agent.enabled:"${share.name}:name:" is being indexed.`
    )
    this.reload()
    this.changed.emit()
  }

  disable(share: AgentShare) {
    this.run(`share-${share.id}`, this.agentService.disableShare(share.id), {
      next: () => {
        this.toastService.showInfo(
          $localize`:@@sources.agent.disabled:"${share.name}:name:" is no longer indexed. Its documents stay in Paperless.`
        )
        this.reload()
        this.changed.emit()
      },
      error: (e) =>
        this.toastService.showError(
          $localize`:@@sources.agent.disableFailed:The folder could not be disabled.`,
          e
        ),
    })
  }

  /** Include/exclude rules of the folder's source, as for OneDrive. */
  editRules(share: AgentShare) {
    if (share.drive === null) return
    this.run(`rules-${share.id}`, this.sourcesService.getDrive(share.drive), {
      next: (drive) => {
        const modal = this.modalService.open(DriveRulesDialogComponent, {
          backdrop: 'static',
          size: 'xl',
          scrollable: true,
        })
        modal.componentInstance.drive.set(drive)
        modal.closed.subscribe(() => {
          this.reload(true)
          this.changed.emit()
        })
      },
      error: (e) =>
        this.toastService.showError(
          $localize`:@@sources.rulesDialog.loadFailed:The rules could not be loaded.`,
          e
        ),
    })
  }

  // --- helpers ---

  isBusy(key: string): boolean {
    return this.busy().has(key)
  }

  private run<T>(
    key: string,
    request: Observable<T>,
    handlers: { next: (value: T) => void; error: (e: any) => void }
  ) {
    this.setBusy(key, true)
    request.subscribe({
      next: (value) => {
        this.setBusy(key, false)
        handlers.next(value)
      },
      error: (e) => {
        this.setBusy(key, false)
        handlers.error(e)
      },
    })
  }

  private setBusy(key: string, value: boolean) {
    const next = new Set(this.busy())
    if (value) {
      next.add(key)
    } else {
      next.delete(key)
    }
    this.busy.set(next)
  }

  statusClass(status: AgentDeviceStatus): string {
    switch (status) {
      case 'online':
        return 'text-bg-success'
      case 'paused':
        return 'text-bg-info'
      case 'update_required':
        return 'text-bg-warning'
      case 'revoked':
        return 'text-bg-danger'
      default:
        return 'text-bg-secondary'
    }
  }
}
