import {
  Component,
  OnInit,
  computed,
  inject,
  output,
  signal,
} from '@angular/core'
import { FormsModule } from '@angular/forms'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import {
  AvailableDrive,
  DriveTarget,
  FolderEntry,
  RuleErrors,
  RulePreview,
  RuleSpec,
  SourceAccount,
  SourceAdapterType,
  SourceDrive,
  accountLabel,
  nameErrorMessage,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { PathTestComponent } from '../path-test/path-test.component'
import { RulePreviewComponent } from '../rule-preview/rule-preview.component'
import { RulesEditorComponent } from '../rules-editor/rules-editor.component'

const NEW_ACCOUNT_PREFIX = 'new:'

/**
 * Add a source: choose an account and a folder, name it, and set include
 * and exclude rules with a live preview before anything is saved.
 */
@Component({
  selector: 'pngx-sources-add-source-dialog',
  templateUrl: './add-source-dialog.component.html',
  imports: [
    FormsModule,
    BootstrapIconComponent,
    RulesEditorComponent,
    RulePreviewComponent,
    PathTestComponent,
  ],
})
export class AddSourceDialogComponent implements OnInit {
  readonly accountLabel = accountLabel
  private readonly sourcesService = inject(SourcesService)
  readonly activeModal = inject(NgbActiveModal)

  readonly succeeded = output<SourceDrive>()

  // Set by the opener
  accounts = signal<SourceAccount[]>([])
  adapters = signal<SourceAdapterType[]>([])

  readonly accountChoice = signal<string>('')
  readonly account = signal<SourceAccount | null>(null)
  readonly adapter = computed(() =>
    this.adapters().find((a) => a.type_key === this.account()?.adapter_type)
  )
  readonly interactive = computed(
    () => !!this.adapter()?.capabilities.interactive_auth
  )
  /** Adapters without sign-in that have no account yet (e.g. local folder). */
  readonly newAccountTypes = computed(() =>
    this.adapters().filter(
      (a) =>
        !a.capabilities.interactive_auth &&
        !this.accounts().some((acc) => acc.adapter_type === a.type_key)
    )
  )

  // Local folder
  readonly localPath = signal('')

  // Drives with sign-in
  readonly availableDrives = signal<AvailableDrive[]>([])
  readonly driveSearch = signal('')
  readonly selectedDrive = signal<AvailableDrive | null>(null)
  readonly folderPath = signal('/')
  readonly folders = signal<FolderEntry[]>([])
  readonly loadingDrives = signal(false)
  readonly loadingFolders = signal(false)

  readonly name = signal('')
  readonly rules = signal<RuleSpec[]>([])
  readonly ruleErrors = signal<RuleErrors>([])
  readonly preview = signal<RulePreview | null>(null)
  readonly caseSensitive = signal(false)

  readonly saving = signal(false)
  readonly error = signal<string | null>(null)

  readonly externalId = computed(() =>
    this.interactive()
      ? (this.selectedDrive()?.external_id ?? '')
      : this.localPath().trim()
  )

  readonly rootPath = computed(() =>
    this.interactive() ? this.folderPath() : '/'
  )

  readonly target = computed<DriveTarget | null>(() => {
    const account = this.account()
    const externalId = this.externalId()
    if (!account?.id || !externalId) return null
    if (!this.interactive() && !externalId.startsWith('/')) return null
    return {
      account: account.id,
      kind: this.interactive()
        ? (this.selectedDrive()?.kind ?? 'other')
        : 'local',
      external_id: externalId,
      root_path: this.rootPath(),
      case_sensitive: this.caseSensitive(),
    }
  })

  readonly canSave = computed(
    () => !!this.target() && !!this.name().trim() && !this.saving()
  )

  ngOnInit() {
    this.sourcesService
      .defaultRules()
      .subscribe((rules) => this.rules.set(rules.map((r) => ({ ...r }))))
    const usable = this.accounts().filter((a) => a.status !== 'reauth_required')
    if (usable.length === 1 && this.newAccountTypes().length === 0) {
      this.chooseAccount(String(usable[0].id))
    }
  }

  newAccountValue(adapter: SourceAdapterType): string {
    return NEW_ACCOUNT_PREFIX + adapter.type_key
  }

  chooseAccount(choice: string) {
    this.accountChoice.set(choice)
    this.error.set(null)
    this.selectedDrive.set(null)
    this.availableDrives.set([])
    this.folders.set([])
    this.folderPath.set('/')
    if (choice.startsWith(NEW_ACCOUNT_PREFIX)) {
      const adapter = this.adapters().find(
        (a) => a.type_key === choice.slice(NEW_ACCOUNT_PREFIX.length)
      )
      if (!adapter) return
      this.sourcesService
        .createAccount({
          adapter_type: adapter.type_key,
          name: adapter.display_name,
          kind: 'other',
        })
        .subscribe({
          next: (account) => {
            this.accounts.set([...this.accounts(), account])
            this.accountChoice.set(String(account.id))
            this.account.set(account)
          },
          error: (e) => this.setError(e),
        })
      return
    }
    const account = this.accounts().find((a) => String(a.id) === choice) ?? null
    this.account.set(account)
    if (account && this.interactive()) {
      this.loadDrives()
    }
  }

  loadDrives() {
    const account = this.account()
    if (!account?.id) return
    this.loadingDrives.set(true)
    this.sourcesService
      .availableDrives(account.id, this.driveSearch().trim() || null)
      .subscribe({
        next: (drives) => {
          this.loadingDrives.set(false)
          this.availableDrives.set(drives)
        },
        error: (e) => {
          this.loadingDrives.set(false)
          this.setError(e)
        },
      })
  }

  selectDrive(drive: AvailableDrive) {
    this.selectedDrive.set(drive)
    if (!this.name()) this.name.set(drive.name)
    this.openFolder('/')
  }

  openFolder(path: string) {
    const account = this.account()
    const drive = this.selectedDrive()
    if (!account?.id || !drive) return
    this.folderPath.set(path)
    this.loadingFolders.set(true)
    this.sourcesService.folders(account.id, drive.external_id, path).subscribe({
      next: (folders) => {
        this.loadingFolders.set(false)
        this.folders.set(folders)
      },
      error: (e) => {
        this.loadingFolders.set(false)
        this.setError(e)
      },
    })
  }

  parentFolder(): string {
    const path = this.folderPath().replace(/\/+$/, '')
    const index = path.lastIndexOf('/')
    return index <= 0 ? '/' : path.slice(0, index)
  }

  localPathChanged(value: string) {
    this.localPath.set(value)
    if (!this.name() || this.name() === this.lastAutoName) {
      const parts = value.trim().replace(/\/+$/, '').split('/')
      this.lastAutoName = parts[parts.length - 1] || ''
      this.name.set(this.lastAutoName)
    }
  }
  private lastAutoName = ''

  save() {
    const target = this.target()
    if (!target || !this.canSave()) return
    this.saving.set(true)
    this.error.set(null)
    const drive: SourceDrive = {
      account: target.account,
      kind: target.kind,
      external_id: target.external_id,
      root_path: target.root_path,
      name: this.name().trim(),
      web_url: this.selectedDrive()?.web_url ?? '',
      case_sensitive: this.caseSensitive(),
      rules: this.rules().filter((r) => r.expression?.trim()),
    }
    this.sourcesService.createDrive(drive).subscribe({
      next: (saved) => {
        this.saving.set(false)
        this.succeeded.emit(saved)
        this.activeModal.close(saved)
      },
      error: (e) => {
        this.saving.set(false)
        this.setError(e)
      },
    })
  }

  private setError(e: any) {
    const body = e?.error ?? {}
    if (Array.isArray(body.rules)) {
      const sent = this.rules()
      const errors: RuleErrors = sent.map(() => ({}))
      let apiIndex = 0
      sent.forEach((r, i) => {
        if (r.expression?.trim()) errors[i] = body.rules[apiIndex++] ?? {}
      })
      this.ruleErrors.set(errors)
      this.error.set(
        $localize`:@@sources.add.invalidRules:Some rules are invalid.`
      )
      return
    }
    if (body.code === 'reauth_required') {
      this.error.set(
        $localize`:@@sources.add.reauth:The account must be signed in again.`
      )
      return
    }
    const messages: string[] = []
    if (typeof body.detail === 'string') messages.push(body.detail)
    if (body.name) messages.push(nameErrorMessage(body.name))
    for (const key of Object.keys(body)) {
      if (key === 'detail' || key === 'code' || key === 'name') continue
      const value = body[key]
      messages.push(Array.isArray(value) ? value.join(' ') : String(value))
    }
    this.error.set(
      messages.join(' ') ||
        $localize`:@@sources.add.failed:The source could not be saved.`
    )
  }
}
