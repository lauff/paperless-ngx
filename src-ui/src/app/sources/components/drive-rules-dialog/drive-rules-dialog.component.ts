import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { FormsModule } from '@angular/forms'
import { NgbActiveModal, NgbNavModule } from '@ng-bootstrap/ng-bootstrap'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { ToastService } from 'src/app/services/toast.service'
import {
  DriveTarget,
  IgnoredItem,
  RuleErrors,
  RulePreview,
  RuleSpec,
  SourceDrive,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { PathTestComponent } from '../path-test/path-test.component'
import { RulePreviewComponent } from '../rule-preview/rule-preview.component'
import { RulesEditorComponent } from '../rules-editor/rules-editor.component'

export const IGNORED_PAGE_SIZE = 50

/**
 * Edit the rules of an existing source (with preview and path test) and
 * manage its ignored files. Saving replaces all rules and queues a sync.
 */
@Component({
  selector: 'pngx-sources-drive-rules-dialog',
  templateUrl: './drive-rules-dialog.component.html',
  imports: [
    FormsModule,
    NgbNavModule,
    CustomDatePipe,
    RulesEditorComponent,
    RulePreviewComponent,
    PathTestComponent,
  ],
})
export class DriveRulesDialogComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)
  readonly activeModal = inject(NgbActiveModal)

  // Set by the opener
  drive = signal<SourceDrive | null>(null)

  activeTab = 'rules'

  readonly rules = signal<RuleSpec[]>([])
  private readonly savedRules = signal<RuleSpec[]>([])
  readonly loaded = signal(false)
  readonly ruleErrors = signal<RuleErrors>([])
  readonly preview = signal<RulePreview | null>(null)
  readonly saving = signal(false)
  readonly error = signal<string | null>(null)

  readonly ignored = signal<IgnoredItem[]>([])
  readonly ignoredCount = signal(0)
  readonly ignoredPage = signal(1)
  readonly loadingIgnored = signal(false)
  readonly savingPhotoHeuristic = signal(false)

  readonly target = computed<DriveTarget | null>(() => {
    const drive = this.drive()
    return drive?.id ? { id: drive.id } : null
  })

  readonly dirty = computed(
    () =>
      JSON.stringify(this.normalized(this.rules())) !==
      JSON.stringify(this.savedRules())
  )

  private normalized(rules: RuleSpec[]): RuleSpec[] {
    return rules
      .filter((r) => r.expression?.trim())
      .map((r) => ({
        kind: r.kind,
        expression: r.expression.trim(),
        comment: r.comment ?? '',
      }))
  }

  ngOnInit() {
    const drive = this.drive()
    if (!drive?.id) return
    this.sourcesService.getRules(drive.id).subscribe({
      next: (rules) => {
        const specs = rules.map((r) => ({
          kind: r.kind,
          expression: r.expression,
          comment: r.comment ?? '',
        }))
        this.savedRules.set(this.normalized(specs))
        this.rules.set(specs)
        this.loaded.set(true)
      },
      error: () =>
        this.error.set(
          $localize`:@@sources.rulesDialog.loadFailed:The rules could not be loaded.`
        ),
    })
    this.loadIgnored(1)
  }

  save() {
    const drive = this.drive()
    if (!drive?.id || this.saving()) return
    this.saving.set(true)
    this.error.set(null)
    const rules = this.normalized(this.rules())
    this.sourcesService.replaceRules(drive.id, rules).subscribe({
      next: () => {
        this.saving.set(false)
        this.savedRules.set(rules)
        this.toastService.showInfo(
          $localize`:@@sources.rulesDialog.saved:Rules of "${drive.name}:name:" saved. A sync was started.`
        )
        this.activeModal.close(true)
      },
      error: (e) => {
        this.saving.set(false)
        const body = e?.error ?? {}
        if (Array.isArray(body.rules)) {
          const errors: RuleErrors = this.rules().map(() => ({}))
          let apiIndex = 0
          this.rules().forEach((r, i) => {
            if (r.expression?.trim()) errors[i] = body.rules[apiIndex++] ?? {}
          })
          this.ruleErrors.set(errors)
          this.error.set(
            $localize`:@@sources.rulesDialog.invalid:Some rules are invalid.`
          )
        } else {
          this.error.set(
            body.detail ||
              $localize`:@@sources.rulesDialog.saveFailed:The rules could not be saved.`
          )
        }
      },
    })
  }

  loadIgnored(page: number) {
    const drive = this.drive()
    if (!drive?.id) return
    this.loadingIgnored.set(true)
    this.sourcesService
      .listIgnored(drive.id, page, IGNORED_PAGE_SIZE)
      .subscribe({
        next: (result) => {
          this.loadingIgnored.set(false)
          this.ignored.set(result.results)
          this.ignoredCount.set(result.count)
          this.ignoredPage.set(page)
        },
        error: () => this.loadingIgnored.set(false),
      })
  }

  get ignoredPages(): number {
    return Math.max(1, Math.ceil(this.ignoredCount() / IGNORED_PAGE_SIZE))
  }

  setPhotoHeuristic(enabled: boolean) {
    const drive = this.drive()
    if (!drive?.id || this.savingPhotoHeuristic()) return
    this.savingPhotoHeuristic.set(true)
    this.sourcesService
      .updateDrive(drive.id, { photo_heuristic: enabled })
      .subscribe({
        next: (updated) => {
          this.savingPhotoHeuristic.set(false)
          this.drive.set({ ...drive, photo_heuristic: updated.photo_heuristic })
          this.toastService.showInfo(
            updated.photo_heuristic
              ? $localize`:@@sources.photos.enabled:New images that look like photos are ignored from now on.`
              : $localize`:@@sources.photos.disabled:New images are indexed again without the photo check.`
          )
        },
        error: (e) => {
          this.savingPhotoHeuristic.set(false)
          this.drive.set({ ...drive })
          this.toastService.showError(
            $localize`:@@sources.photos.failed:The setting could not be saved.`,
            e
          )
        },
      })
  }

  reinclude(item: IgnoredItem) {
    this.sourcesService.reinclude(item.id).subscribe({
      next: () => {
        this.toastService.showInfo(
          $localize`:@@sources.ignored.reincluded:${item.path}:path: will be indexed again with the next sync.`
        )
        const page =
          this.ignored().length === 1 && this.ignoredPage() > 1
            ? this.ignoredPage() - 1
            : this.ignoredPage()
        this.loadIgnored(page)
      },
      error: (e) =>
        this.toastService.showError(
          $localize`:@@sources.ignored.reincludeFailed:The file could not be re-included.`,
          e
        ),
    })
  }
}
