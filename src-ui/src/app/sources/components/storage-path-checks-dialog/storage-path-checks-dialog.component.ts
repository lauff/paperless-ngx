import { Component, computed, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { StoragePathCheckPlan } from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'

export const CHECKS_PAGE_SIZE = 50

/**
 * Checks the rules of the storage paths again for existing documents (#214):
 * lists the documents that get another one before anything is changed. Fixed
 * documents are only set back to automatic on request.
 */
@Component({
  selector: 'pngx-sources-storage-path-checks-dialog',
  templateUrl: './storage-path-checks-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class StoragePathChecksDialogComponent {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  readonly plan = signal<StoragePathCheckPlan | null>(null)
  readonly error = signal<string | null>(null)
  readonly busy = signal(false)
  readonly includeFixed = signal(false)
  private readonly limit = signal(CHECKS_PAGE_SIZE)
  private selection: DocumentSelectionQuery

  readonly shown = computed(
    () => this.plan()?.changes.slice(0, this.limit()) ?? []
  )
  readonly waiting = computed(
    () => this.plan()?.changes.filter((change) => change.waiting).length ?? 0
  )
  /** Exactly what the preview is about, even if the selection was a filter. */
  private readonly documents = computed(() => {
    const plan = this.plan()
    if (!plan) return []
    return [
      ...new Set([
        ...plan.changes.map((change) => change.document),
        ...plan.set_automatic,
      ]),
    ]
  })
  readonly nothingToDo = computed(() => !this.documents().length)

  load(selection: DocumentSelectionQuery, includeFixed: boolean) {
    this.selection = selection
    this.includeFixed.set(includeFixed)
    this.plan.set(null)
    this.error.set(null)
    this.sourcesService
      .previewStoragePathChecks(selection, includeFixed)
      .subscribe({
        next: (plan) => {
          if (this.includeFixed() === includeFixed) this.plan.set(plan)
        },
        error: (e) =>
          this.error.set(
            e.error?.documents ??
              $localize`:@@sources.moves.previewFailed:The preview could not be loaded.`
          ),
      })
  }

  setIncludeFixed(includeFixed: boolean) {
    this.load(this.selection, includeFixed)
  }

  showMore() {
    this.limit.update((n) => n + CHECKS_PAGE_SIZE)
  }

  start() {
    this.busy.set(true)
    this.sourcesService
      .checkStoragePaths(this.documents(), this.includeFixed())
      .subscribe({
        next: ({ count }) => {
          this.activeModal.close(count)
          this.toastService.showInfo(
            $localize`:@@sources.checks.done:Documents whose storage path is checked in the background: ${count}:count:`
          )
        },
        error: (e) => {
          this.busy.set(false)
          this.toastService.showError(
            $localize`:@@sources.checks.failed:The storage paths could not be checked.`,
            e
          )
        },
      })
  }
}
