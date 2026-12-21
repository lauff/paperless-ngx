import {
  Component,
  DestroyRef,
  OnInit,
  computed,
  inject,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import { FormsModule } from '@angular/forms'
import { ActivatedRoute, Router } from '@angular/router'
import { NgbDropdownModule, NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { forkJoin, interval } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { PageHeaderComponent } from 'src/app/components/common/page-header/page-header.component'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { ToastService } from 'src/app/services/toast.service'
import {
  AccountKind,
  BacklogProgress,
  DriveHealth,
  SourceAccount,
  SourceAdapterType,
  SourceDrive,
  accountLabel,
  accountSecondaryName,
  duplicateNameMessage,
  nameErrorMessage,
  nameKey,
} from '../../data/sources'
import { WINDOWS_AGENT_ADAPTER } from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { AddSourceDialogComponent } from '../add-source-dialog/add-source-dialog.component'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { WindowsAgentsComponent } from '../windows-agents/windows-agents.component'

/** How often the page refreshes while a drive's backlog is being worked off. */
export const BACKLOG_REFRESH_MS = 30000

/** Navigates the browser; replaced in tests. */
export const browserNavigation = {
  assign(url: string) {
    window.location.assign(url)
  },
}

/**
 * Sources page: connected accounts, indexed sources with their sync status,
 * and the entry points for adding sources and editing their rules.
 */
@Component({
  selector: 'pngx-sources-page',
  templateUrl: './sources-page.component.html',
  imports: [
    FormsModule,
    NgbDropdownModule,
    BootstrapIconComponent,
    PageHeaderComponent,
    CustomDatePipe,
    WindowsAgentsComponent,
  ],
})
export class SourcesPageComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)
  private readonly route = inject(ActivatedRoute)
  private readonly router = inject(Router)
  private readonly destroyRef = inject(DestroyRef)

  readonly loading = signal(true)
  readonly enabled = signal(true)
  readonly accounts = signal<SourceAccount[]>([])
  readonly drives = signal<SourceDrive[]>([])
  readonly adapters = signal<SourceAdapterType[]>([])
  readonly syncing = signal<Set<number>>(new Set())
  readonly retrying = signal<Set<number>>(new Set())
  /** Drive whose name is being edited, its draft and error. */
  readonly renaming = signal<number | null>(null)
  readonly renameValue = signal('')
  readonly renameError = signal<string | null>(null)
  readonly renameSaving = signal(false)

  /** Some drive still has files waiting or being consumed. */
  readonly backlogRunning = computed(() =>
    this.drives().some((d) => this.backlogActive(d.backlog))
  )

  /** Windows PCs are listed in their own card, not as accounts. */
  readonly listedAccounts = computed(() =>
    this.accounts().filter((a) => a.adapter_type !== WINDOWS_AGENT_ADAPTER)
  )

  readonly hasWindowsAgent = computed(() =>
    this.adapters().some((a) => a.type_key === WINDOWS_AGENT_ADAPTER)
  )

  readonly signInAdapters = computed(() =>
    this.adapters().filter((a) => a.capabilities.interactive_auth)
  )

  ngOnInit() {
    this.handleReturnFromSignIn()
    this.reload()
    // poll only while an initial indexing is running
    interval(BACKLOG_REFRESH_MS)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        if (!this.loading() && this.backlogRunning()) this.refreshDrives()
      })
  }

  /** Reloads only the drives, quietly (backlog progress). */
  refreshDrives() {
    this.sourcesService.listDrives().subscribe({
      next: (drives) => this.drives.set(drives),
      error: () => {},
    })
  }

  reload() {
    this.loading.set(true)
    forkJoin({
      status: this.sourcesService.status(),
      accounts: this.sourcesService.listAccounts(),
      drives: this.sourcesService.listDrives(),
      adapters: this.sourcesService.adapters(),
    }).subscribe({
      next: ({ status, accounts, drives, adapters }) => {
        this.enabled.set(status.enabled)
        this.accounts.set(accounts)
        this.drives.set(drives)
        this.adapters.set(adapters)
        this.loading.set(false)
      },
      error: (e) => {
        this.loading.set(false)
        this.toastService.showError(
          $localize`:@@sources.page.loadFailed:Sources could not be loaded.`,
          e
        )
      },
    })
  }

  /** Shows the result of a sign-in and removes the query parameters. */
  private handleReturnFromSignIn() {
    const params = this.route.snapshot.queryParamMap
    const connected = params.get('connected')
    const error = params.get('connect_error')
    const consent = params.get('admin_consent')
    if (!connected && !error && !consent) return
    if (connected) {
      this.toastService.showInfo(
        $localize`:@@sources.page.connected:Account connected. You can now add its drives as sources.`
      )
    } else if (consent) {
      this.toastService.showInfo(
        $localize`:@@sources.page.adminConsent:Admin consent granted. Users of the organization can now connect their accounts.`
      )
    } else {
      this.toastService.showError(
        $localize`:@@sources.page.connectFailed:Signing in failed: ${error}:error:`
      )
    }
    this.router.navigate([], {
      relativeTo: this.route,
      queryParams: {},
      replaceUrl: true,
    })
  }

  // --- accounts ---

  connect(
    adapter: SourceAdapterType,
    kind: AccountKind | null,
    account: SourceAccount | null = null
  ) {
    this.sourcesService
      .connect(adapter.type_key, kind, account?.id ?? null)
      .subscribe({
        next: ({ authorize_url }) => browserNavigation.assign(authorize_url),
        error: (e) =>
          this.toastService.showError(
            $localize`:@@sources.page.connectStartFailed:The sign-in could not be started.`,
            e
          ),
      })
  }

  reauthenticate(account: SourceAccount) {
    const adapter = this.adapterOf(account)
    if (adapter) this.connect(adapter, account.kind, account)
  }

  adapterOf(account: SourceAccount): SourceAdapterType | undefined {
    return this.adapters().find((a) => a.type_key === account.adapter_type)
  }

  deleteAccount(account: SourceAccount) {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    modal.componentInstance.title = $localize`:@@sources.page.deleteAccountTitle:Remove account`
    modal.componentInstance.messageBold = $localize`:@@sources.page.deleteAccountBold:Remove "${account.name}:name:" and all its sources from Paperless?`
    modal.componentInstance.message = $localize`:@@sources.page.deleteKeepsFiles:The files in the source are not touched. Documents that are only indexed from there lose their original.`
    modal.componentInstance.btnClass = 'btn-danger'
    modal.componentInstance.btnCaption = $localize`:@@sources.page.remove:Remove`
    modal.componentInstance.confirmClicked.subscribe(() => {
      modal.componentInstance.buttonsEnabled.set(false)
      this.sourcesService.deleteAccount(account.id).subscribe({
        next: () => {
          modal.close()
          this.reload()
        },
        error: (e) => {
          modal.componentInstance.buttonsEnabled.set(true)
          this.toastService.showError(
            $localize`:@@sources.page.deleteFailed:Removing failed.`,
            e
          )
        },
      })
    })
  }

  // --- drives ---

  addSource() {
    const modal = this.modalService.open(AddSourceDialogComponent, {
      backdrop: 'static',
      size: 'xl',
      scrollable: true,
    })
    const dialog: AddSourceDialogComponent = modal.componentInstance
    // Windows PCs are added by pairing, not in this dialog
    dialog.accounts.set(this.listedAccounts())
    dialog.adapters.set(
      this.adapters().filter((a) => a.type_key !== WINDOWS_AGENT_ADAPTER)
    )
    dialog.succeeded.subscribe((drive) => {
      this.toastService.showInfo(
        $localize`:@@sources.page.added:Source "${drive.name}:name:" added.`
      )
      this.reload()
    })
  }

  editRules(drive: SourceDrive) {
    const modal = this.modalService.open(DriveRulesDialogComponent, {
      backdrop: 'static',
      size: 'xl',
      scrollable: true,
    })
    modal.componentInstance.drive.set(drive)
    modal.closed.subscribe(() => this.reload())
  }

  syncNow(drive: SourceDrive) {
    this.setSyncing(drive.id, true)
    this.sourcesService.syncDrive(drive.id).subscribe({
      next: () => {
        this.setSyncing(drive.id, false)
        this.toastService.showInfo(
          $localize`:@@sources.page.syncQueued:Sync of "${drive.name}:name:" started.`
        )
      },
      error: (e) => {
        this.setSyncing(drive.id, false)
        const message =
          e?.error?.code === 'disabled'
            ? $localize`:@@sources.page.syncDisabled:Syncing is switched off (PAPERLESS_SOURCES_ENABLED).`
            : $localize`:@@sources.page.syncFailed:The sync could not be started.`
        this.toastService.showError(message, e)
      },
    })
  }

  private setSyncing(id: number, value: boolean) {
    this.syncing.set(toggled(this.syncing(), id, value))
  }

  retryFailed(drive: SourceDrive) {
    this.retrying.set(toggled(this.retrying(), drive.id, true))
    this.sourcesService.retryFailed(drive.id).subscribe({
      next: ({ queued }) => {
        this.retrying.set(toggled(this.retrying(), drive.id, false))
        this.toastService.showInfo(
          $localize`:@@sources.page.retryQueued:${queued}:count: failed files of "${drive.name}:name:" queued again.`
        )
        this.refreshDrives()
      },
      error: (e) => {
        this.retrying.set(toggled(this.retrying(), drive.id, false))
        this.toastService.showError(
          $localize`:@@sources.page.retryFailedError:The failed files could not be queued again.`,
          e
        )
      },
    })
  }

  readonly accountLabel = accountLabel
  readonly accountSecondaryName = accountSecondaryName

  /** The drive's account, labelled like in the accounts card. */
  driveAccountLabel(drive: SourceDrive): string {
    const account = this.accounts().find((a) => a.id === drive.account)
    return account ? accountLabel(account) : (drive.account_name ?? '')
  }

  startRename(drive: SourceDrive) {
    this.renameValue.set(drive.name)
    this.renameError.set(null)
    this.renaming.set(drive.id)
  }

  cancelRename() {
    this.renaming.set(null)
    this.renameError.set(null)
  }

  /** Another source already uses this name (case and outer spaces ignored). */
  nameTaken(name: string, exceptId: number): boolean {
    const key = nameKey(name)
    return this.drives().some(
      (d) => d.id !== exceptId && nameKey(d.name) === key
    )
  }

  saveRename(drive: SourceDrive) {
    if (this.renameSaving()) return
    const name = this.renameValue().trim()
    if (!name) {
      this.renameError.set(
        $localize`:@@sources.page.nameRequired:Please enter a name.`
      )
      return
    }
    if (name === drive.name) {
      this.cancelRename()
      return
    }
    if (this.nameTaken(name, drive.id)) {
      this.renameError.set(duplicateNameMessage())
      return
    }
    this.renameSaving.set(true)
    this.sourcesService.updateDrive(drive.id, { name }).subscribe({
      next: (saved) => {
        this.renameSaving.set(false)
        this.renaming.set(null)
        this.drives.set(
          this.drives().map((d) =>
            d.id === drive.id ? { ...d, name: saved?.name ?? name } : d
          )
        )
      },
      error: (e) => {
        this.renameSaving.set(false)
        if (e?.status === 400 && e?.error?.name) {
          this.renameError.set(nameErrorMessage(e.error.name))
          return
        }
        this.toastService.showError(
          $localize`:@@sources.page.updateFailed:Saving failed.`,
          e
        )
      },
    })
  }

  toggleActive(drive: SourceDrive) {
    this.sourcesService
      .updateDrive(drive.id, { active: !drive.active })
      .subscribe({
        next: () => this.reload(),
        error: (e) =>
          this.toastService.showError(
            $localize`:@@sources.page.updateFailed:Saving failed.`,
            e
          ),
      })
  }

  deleteDrive(drive: SourceDrive) {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    modal.componentInstance.title = $localize`:@@sources.page.deleteDriveTitle:Remove source`
    modal.componentInstance.messageBold = $localize`:@@sources.page.deleteDriveBold:Remove "${drive.name}:name:" from Paperless?`
    modal.componentInstance.message = $localize`:@@sources.page.deleteKeepsFiles:The files in the source are not touched. Documents that are only indexed from there lose their original.`
    modal.componentInstance.btnClass = 'btn-danger'
    modal.componentInstance.btnCaption = $localize`:@@sources.page.remove:Remove`
    modal.componentInstance.confirmClicked.subscribe(() => {
      modal.componentInstance.buttonsEnabled.set(false)
      this.sourcesService.deleteDrive(drive.id).subscribe({
        next: () => {
          modal.close()
          this.reload()
        },
        error: (e) => {
          modal.componentInstance.buttonsEnabled.set(true)
          this.toastService.showError(
            $localize`:@@sources.page.deleteFailed:Removing failed.`,
            e
          )
        },
      })
    })
  }

  // --- display helpers ---

  healthClass(health: DriveHealth | undefined): string {
    switch (health) {
      case 'ok':
        return 'text-bg-success'
      case 'error':
        return 'text-bg-danger'
      case 'reauth_required':
      case 'offline':
        return 'text-bg-warning'
      default:
        return 'text-bg-secondary'
    }
  }

  /** Files waiting or being consumed. */
  backlogActive(backlog: BacklogProgress | undefined): boolean {
    return !!backlog && backlog.pending + backlog.processing > 0
  }

  /** Anything to show: work left or failed files. */
  hasBacklog(backlog: BacklogProgress | undefined): boolean {
    return this.backlogActive(backlog) || (backlog?.failed ?? 0) > 0
  }

  /** "about 3 h" style estimate of the time left. */
  etaText(seconds: number | null | undefined): string {
    if (seconds === null || seconds === undefined) {
      return $localize`:@@sources.backlog.etaUnknown:estimating time left`
    }
    if (seconds < 60) {
      return $localize`:@@sources.backlog.etaUnderMinute:less than a minute left`
    }
    if (seconds < 3600) {
      const minutes = Math.round(seconds / 60)
      return $localize`:@@sources.backlog.etaMinutes:about ${minutes}:count: min left`
    }
    if (seconds < 48 * 3600) {
      const hours = Math.round(seconds / 3600)
      return $localize`:@@sources.backlog.etaHours:about ${hours}:count: h left`
    }
    const days = Math.round(seconds / 86400)
    return $localize`:@@sources.backlog.etaDays:about ${days}:count: days left`
  }

  countsSummary(drive: SourceDrive): string {
    const counts = drive.sync_state?.last_counts ?? {}
    return Object.entries(counts)
      .filter(([, value]) => value)
      .map(([key, value]) => `${key}: ${value}`)
      .join(', ')
  }
}

function toggled(set: Set<number>, id: number, value: boolean): Set<number> {
  const next = new Set(set)
  if (value) {
    next.add(id)
  } else {
    next.delete(id)
  }
  return next
}
