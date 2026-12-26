import { Clipboard } from '@angular/cdk/clipboard'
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
import { PageHeaderComponent } from 'src/app/components/common/page-header/page-header.component'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { ToastService } from 'src/app/services/toast.service'
import {
  AccountKind,
  BacklogProgress,
  DriveHealth,
  PermissionsTarget,
  RemovalTarget,
  SourceAccount,
  SourceAdapterType,
  SourceCapabilities,
  SourceDrive,
  SplitProgress,
  accountLabel,
  accountSecondaryName,
  duplicateNameMessage,
  nameErrorMessage,
  nameKey,
} from '../../data/sources'
import {
  DEFAULT_TRASH_FOLDER,
  SourceMode,
  modeLabel,
} from '../../data/storage-location'
import { WINDOWS_AGENT_ADAPTER } from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { AddSourceDialogComponent } from '../add-source-dialog/add-source-dialog.component'
import { DriveRulesDialogComponent } from '../drive-rules-dialog/drive-rules-dialog.component'
import { PhotoSearchDialogComponent } from '../photo-search-dialog/photo-search-dialog.component'
import { ProblemsDialogComponent } from '../problems-dialog/problems-dialog.component'
import { RemoveSourceDialogComponent } from '../remove-source-dialog/remove-source-dialog.component'
import { FileChangesComponent } from '../file-changes/file-changes.component'
import { FileDeletionsComponent } from '../file-deletions/file-deletions.component'
import { SourceOwnerComponent } from '../source-owner/source-owner.component'
import { openPermissionsDialog } from '../source-permissions-dialog/open-permissions-dialog'
import { StoragePathReviewComponent } from '../storage-path-review/storage-path-review.component'
import { WindowsAgentsComponent } from '../windows-agents/windows-agents.component'

/** How often the page refreshes while a drive's backlog is being worked off. */
export const BACKLOG_REFRESH_MS = 30000

/** How often it refreshes while a source is being removed with its documents. */
export const REMOVAL_REFRESH_MS = 5000

/** How long the confirmation next to a copied short name stays. */
export const COPIED_MS = 3000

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
    SourceOwnerComponent,
    FileChangesComponent,
    FileDeletionsComponent,
    StoragePathReviewComponent,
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
  private readonly clipboard = inject(Clipboard)

  readonly loading = signal(true)
  readonly enabled = signal(true)
  readonly accounts = signal<SourceAccount[]>([])
  readonly drives = signal<SourceDrive[]>([])
  readonly adapters = signal<SourceAdapterType[]>([])
  /** Giving every file its own document, or the result (#188). */
  readonly splitting = signal<SplitProgress | null>(null)
  readonly syncing = signal<Set<number>>(new Set())
  /** Drive whose name is being edited, its draft and error. */
  readonly renaming = signal<number | null>(null)
  readonly renameValue = signal('')
  readonly renameError = signal<string | null>(null)
  readonly renameSaving = signal(false)
  /** Drive whose short name was just copied. */
  readonly copiedShortName = signal<number | null>(null)
  private copiedTimer: ReturnType<typeof setTimeout> | undefined

  /** Some drive still has files waiting or being consumed. */
  readonly backlogRunning = computed(() =>
    this.drives().some((d) => this.backlogActive(d.backlog))
  )

  /** Some source or account is being removed in the background. */
  readonly removalRunning = computed(
    () =>
      this.drives().some((d) => d.health === 'removing') ||
      this.accounts().some((a) => a.removing)
  )

  readonly splitRunning = computed(
    () => !!this.splitting() && !this.splitting().finished_at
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

  /** Path filter that starts with a real short name. */
  readonly pathExample = computed(() => {
    const drive = this.drives().find((d) => d.short_name)
    return drive ? `/${drive.short_name}/*.pdf` : null
  })

  ngOnInit() {
    this.destroyRef.onDestroy(() => clearTimeout(this.copiedTimer))
    this.handleReturnFromSignIn()
    this.reload()
    // poll only while an initial indexing is running
    interval(BACKLOG_REFRESH_MS)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        if (!this.loading() && this.backlogRunning()) this.refreshDrives()
      })
    interval(REMOVAL_REFRESH_MS)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        if (!this.loading() && this.removalRunning()) this.refreshRemoval()
        if (!this.loading() && this.splitRunning()) this.refreshSplit()
      })
  }

  /** Reloads only the drives, quietly (backlog progress). */
  refreshDrives() {
    this.sourcesService.listDrives().subscribe({
      next: (drives) => this.drives.set(drives),
      error: () => {},
    })
  }

  /** Reloads accounts and drives, quietly (removal in progress). */
  private refreshRemoval() {
    forkJoin({
      accounts: this.sourcesService.listAccounts(),
      drives: this.sourcesService.listDrives(),
    }).subscribe({
      next: ({ accounts, drives }) => {
        this.accounts.set(accounts)
        this.drives.set(drives)
      },
      error: () => {},
    })
  }

  /** Reloads the progress of the split, quietly. */
  private refreshSplit() {
    this.sourcesService.status().subscribe({
      next: (status) => this.splitting.set(status.splitting ?? null),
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
        this.splitting.set(status.splitting ?? null)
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
    this.confirmRemoval(
      { type: 'account', id: account.id, name: account.name },
      $localize`:@@sources.page.deleteAccountTitle:Remove account`,
      $localize`:@@sources.page.deleteAccountBold:Remove "${account.name}:name:" and all its sources from Paperless?`
    )
  }

  private confirmRemoval(
    target: RemovalTarget,
    title: string,
    question: string
  ) {
    const modal = this.modalService.open(RemoveSourceDialogComponent, {
      backdrop: 'static',
    })
    const dialog: RemoveSourceDialogComponent = modal.componentInstance
    dialog.target.set(target)
    dialog.title.set(title)
    dialog.question.set(question)
    dialog.removed.subscribe(() => this.reload())
  }

  editPermissions(type: PermissionsTarget['type'], id: number, name: string) {
    openPermissionsDialog(this.modalService, { type, id, name }, () =>
      this.reload()
    )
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

  /** Photos among the documents that are already indexed (#217). */
  findPhotos() {
    const modal = this.modalService.open(PhotoSearchDialogComponent, {
      size: 'xl',
      scrollable: true,
    })
    modal.hidden.subscribe(() => this.refreshDrives())
  }

  /** Failed files by cause, with retry and ignore. */
  showProblems(drive: SourceDrive) {
    const modal = this.modalService.open(ProblemsDialogComponent, {
      size: 'xl',
      scrollable: true,
    })
    modal.componentInstance.drive.set(drive)
    modal.hidden.subscribe(() => this.refreshDrives())
  }

  readonly accountLabel = accountLabel
  readonly accountSecondaryName = accountSecondaryName

  /** The drive's account, labelled like in the accounts card. */
  driveAccountLabel(drive: SourceDrive): string {
    const account = this.accounts().find((a) => a.id === drive.account)
    return account ? accountLabel(account) : (drive.account_name ?? '')
  }

  readonly modeLabel = modeLabel

  private capabilitiesOf(drive: SourceDrive): SourceCapabilities | undefined {
    const account = this.accounts().find((a) => a.id === drive.account)
    return account && this.adapterOf(account)?.capabilities
  }

  /** Modes to choose from; only the current one where it can't be changed. */
  modesOf(drive: SourceDrive): SourceMode[] | null {
    if (!drive.mode) return null
    const capabilities = this.capabilitiesOf(drive)
    if (!capabilities?.modes || capabilities.external_mode) return [drive.mode]
    return capabilities.modes.includes(drive.mode)
      ? capabilities.modes
      : [...capabilities.modes, drive.mode]
  }

  modeHint(drive: SourceDrive): string {
    return this.capabilitiesOf(drive)?.external_mode
      ? $localize`:@@sources.mode.setOnPc:Mode of the source, set on the PC`
      : ''
  }

  changeMode(drive: SourceDrive, select: HTMLSelectElement) {
    this.sourcesService
      .updateDrive(drive.id, { mode: select.value as SourceMode })
      .subscribe({
        next: ({ mode, mode_needs_sign_in, trash_folder }) =>
          this.updateDrive(drive, { mode, mode_needs_sign_in, trash_folder }),
        error: (e) => {
          select.value = drive.mode
          this.toastService.showError(
            $localize`:@@sources.page.updateFailed:Saving failed.`,
            e
          )
        },
      })
  }

  private updateDrive(drive: SourceDrive, changes: Partial<SourceDrive>) {
    this.drives.set(
      this.drives().map((d) => (d.id === drive.id ? { ...d, ...changes } : d))
    )
  }

  readonly defaultTrashFolder = DEFAULT_TRASH_FOLDER

  /** Whether files that Paperless removes there can go to a trash folder. */
  usesTrashFolder(drive: SourceDrive): boolean {
    return (
      ['move_rename', 'move_rename_delete'].includes(drive.mode) &&
      !!this.capabilitiesOf(drive)?.trash_folder
    )
  }

  changeTrashFolder(
    drive: SourceDrive,
    folder: string,
    input: HTMLInputElement
  ) {
    const before = drive.trash_folder ?? ''
    if (folder === before) return
    this.sourcesService
      .updateDrive(drive.id, { trash_folder: folder })
      .subscribe({
        next: ({ trash_folder }) => {
          this.updateDrive(drive, { trash_folder })
          if (input.type !== 'checkbox') input.value = trash_folder
        },
        error: (e) => {
          if (input.type === 'checkbox') input.checked = !!before
          else input.value = before
          this.toastService.showError(
            $localize`:@@sources.page.updateFailed:Saving failed.`,
            e
          )
        },
      })
  }

  reauthenticateDrive(drive: SourceDrive) {
    const account = this.accounts().find((a) => a.id === drive.account)
    if (account) this.reauthenticate(account)
  }

  copyShortName(drive: SourceDrive) {
    clearTimeout(this.copiedTimer)
    if (!this.clipboard.copy(drive.short_name)) {
      this.copiedShortName.set(null)
      this.toastService.showError(
        $localize`:@@sources.page.copyFailed:Copying failed.`
      )
      return
    }
    this.copiedShortName.set(drive.id)
    this.copiedTimer = setTimeout(
      () => this.copiedShortName.set(null),
      COPIED_MS
    )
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
    this.confirmRemoval(
      { type: 'drive', id: drive.id, name: drive.name },
      $localize`:@@sources.page.deleteDriveTitle:Remove source`,
      $localize`:@@sources.page.deleteDriveBold:Remove "${drive.name}:name:" from Paperless?`
    )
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
      case 'removing':
        return 'text-bg-warning'
      default:
        return 'text-bg-secondary'
    }
  }

  /** Files waiting or being consumed. */
  backlogActive(backlog: BacklogProgress | undefined): boolean {
    return !!backlog && backlog.pending + backlog.processing > 0
  }

  /** Like `backlogActive`, without files that wait for another source. */
  backlogWorking(backlog: BacklogProgress): boolean {
    return backlog.pending - (backlog.held ?? 0) + backlog.processing > 0
  }

  /** Why files wait although nothing else is to be done (#188). */
  heldText(backlog: BacklogProgress): string {
    const count = backlog.held
    const names = (backlog.held_for ?? []).join(', ')
    return names
      ? $localize`:@@sources.backlog.heldFor:Files possibly moved from ${names}:names:, waiting for that source up to 24 h: ${count}:count:`
      : $localize`:@@sources.backlog.held:Files possibly moved from a source that cannot be reached, waiting for it up to 24 h: ${count}:count:`
  }

  /** Anything to show: work left or failed files. */
  hasBacklog(backlog: BacklogProgress | undefined): boolean {
    return this.backlogActive(backlog) || (backlog?.failed ?? 0) > 0
  }

  /** Time left, or why there is no estimate. */
  backlogText(backlog: BacklogProgress): string {
    if (backlog.waiting) {
      return $localize`:@@sources.backlog.waiting:waiting for other sources`
    }
    if (backlog.stalled_seconds) {
      const hours = Math.max(1, Math.floor(backlog.stalled_seconds / 3600))
      if (hours < 48) {
        return $localize`:@@sources.backlog.stalledHours:no file finished for ${hours}:count: h`
      }
      const days = Math.floor(hours / 24)
      return $localize`:@@sources.backlog.stalledDays:no file finished for ${days}:count: days`
    }
    return this.etaText(backlog.eta_seconds)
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
