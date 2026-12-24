import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { ToastService } from 'src/app/services/toast.service'
import {
  FileChangeSelection,
  FileDeletion,
  FileDeletionSummary,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const FILE_DELETIONS_PAGE_SIZE = 25

type View = 'confirm' | 'failed'

/**
 * Files of deleted documents an admin has to look at (#194): many at once, which
 * wait for a confirmation, and those that could not be deleted or restored.
 * Shown on the Sources page; renders nothing if there are none.
 */
@Component({
  selector: 'pngx-sources-file-deletions',
  templateUrl: './file-deletions.component.html',
})
export class FileDeletionsComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)

  readonly summary = signal<FileDeletionSummary | null>(null)
  /** The list that is shown */
  readonly view = signal<View | null>(null)
  readonly files = signal<FileDeletion[]>([])
  readonly page = signal(1)
  readonly busy = signal(false)

  readonly pages = computed(() =>
    Math.max(1, Math.ceil(this.countOf(this.view()) / FILE_DELETIONS_PAGE_SIZE))
  )

  ngOnInit() {
    this.reload()
  }

  private countOf(view: View | null): number {
    const summary = this.summary()
    if (!summary || !view) return 0
    return view === 'confirm' ? summary.waiting : summary.failed
  }

  reload() {
    this.sourcesService.fileDeletionSummary().subscribe({
      next: (summary) => {
        this.summary.set(summary)
        if (!this.view()) return
        if (this.countOf(this.view())) {
          this.load(Math.min(this.page(), this.pages()))
        } else {
          this.view.set(null)
        }
      },
      error: () => this.summary.set(null),
    })
  }

  toggle(view: View) {
    this.view.set(this.view() === view ? null : view)
    this.files.set([])
    if (this.view()) this.load(1)
  }

  load(page: number) {
    const view = this.view()
    this.sourcesService
      .listFileDeletions(view, page, FILE_DELETIONS_PAGE_SIZE)
      .subscribe({
        next: (result) => {
          if (this.view() !== view) return
          this.files.set(result.results)
          this.page.set(page)
        },
        error: (e) => this.showError(e),
      })
  }

  confirmAll() {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    const dialog = modal.componentInstance
    dialog.title = $localize`:@@sources.deletions.confirmTitle:Delete files in the sources`
    dialog.messageBold = $localize`:@@sources.deletions.confirmBold:Delete ${this.summary().waiting}:count: files?`
    dialog.message = $localize`:@@sources.deletions.confirmMessage:They go to the recycle bin or the trash folder of their source, if it has one. Files that were changed since are kept.`
    dialog.btnClass = 'btn-danger'
    dialog.btnCaption = $localize`:@@sources.deletions.confirm:Delete files`
    dialog.confirmClicked.subscribe(() => {
      modal.close()
      this.decide('confirm', { all: true })
    })
  }

  decide(
    decision: 'confirm' | 'reject' | 'retry' | 'dismiss',
    selection: FileChangeSelection
  ) {
    this.busy.set(true)
    this.sourcesService.decideFileDeletions(decision, selection).subscribe({
      next: ({ count }) => {
        this.busy.set(false)
        this.toastService.showInfo(this.message(decision, count))
        this.reload()
      },
      error: (e) => this.showError(e),
    })
  }

  private message(decision: string, count: number): string {
    switch (decision) {
      case 'confirm':
        return $localize`:@@sources.deletions.confirmed:Files that are being deleted: ${count}:count:`
      case 'retry':
        return $localize`:@@sources.deletions.retried:Files that are tried again: ${count}:count:`
      default:
        return $localize`:@@sources.deletions.kept:Files that stay in their source: ${count}:count:`
    }
  }

  private showError(e: unknown) {
    this.busy.set(false)
    this.toastService.showError(
      $localize`:@@sources.deletions.failedLoad:The deleted files could not be loaded or changed.`,
      e
    )
  }
}
