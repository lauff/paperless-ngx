import { Component, computed, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { StorageMovePlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const MOVES_PAGE_SIZE = 50

/**
 * "Move to storage path" for documents that were indexed earlier (#195): lists
 * old and new paths, identical files and what has to stay, before anything
 * happens.
 */
@Component({
  selector: 'pngx-sources-storage-moves-dialog',
  templateUrl: './storage-moves-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class StorageMovesDialogComponent {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  readonly plan = signal<StorageMovePlan | null>(null)
  readonly error = signal(false)
  readonly busy = signal(false)
  readonly shownMoves = signal(MOVES_PAGE_SIZE)
  readonly shownRefused = signal(MOVES_PAGE_SIZE)

  readonly moves = computed(
    () => this.plan()?.moves.slice(0, this.shownMoves()) ?? []
  )
  readonly refused = computed(
    () => this.plan()?.refused.slice(0, this.shownRefused()) ?? []
  )
  readonly merges = computed(
    () => this.plan()?.moves.filter((m) => m.identical_file).length ?? 0
  )

  load(selection: DocumentSelectionQuery) {
    this.sourcesService.previewStorageMoves(selection).subscribe({
      next: (plan) => this.plan.set(plan),
      error: (e) => {
        this.error.set(true)
        this.toastService.showError(
          $localize`:@@sources.moves.previewFailed:The preview could not be loaded.`,
          e
        )
      },
    })
  }

  showMoreMoves() {
    this.shownMoves.update((n) => n + MOVES_PAGE_SIZE)
  }

  showMoreRefused() {
    this.shownRefused.update((n) => n + MOVES_PAGE_SIZE)
  }

  /** Exactly the previewed files, even if the selection was a filter. */
  start() {
    this.busy.set(true)
    this.sourcesService
      .moveToStoragePath(this.plan().moves.map((m) => m.document))
      .subscribe({
        next: ({ count, needs_confirmation }) => {
          this.activeModal.close(count)
          this.toastService.showInfo(
            needs_confirmation
              ? $localize`:@@sources.moves.confirm:Files to be moved: ${count}:count:. An administrator has to confirm this on the Sources page.`
              : $localize`:@@sources.moves.started:Files that are being moved: ${count}:count:`
          )
        },
        error: (e) => {
          this.busy.set(false)
          this.toastService.showError(
            $localize`:@@sources.moves.failed:The files could not be moved.`,
            e
          )
        },
      })
  }
}
