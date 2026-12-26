import { Component, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { DocumentListViewService } from 'src/app/services/document-list-view.service'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { IgnoreFilesPlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/**
 * "Ignore files" for selected documents (#216): says how many files are
 * ignored, what is left out, and what happens to the documents. The files
 * themselves are never touched.
 */
@Component({
  selector: 'pngx-sources-ignore-files-dialog',
  templateUrl: './ignore-files-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class IgnoreFilesDialogComponent {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)
  private readonly list = inject(DocumentListViewService)

  readonly plan = signal<IgnoreFilesPlan | null>(null)
  readonly error = signal(false)
  readonly busy = signal(false)

  load(selection: DocumentSelectionQuery) {
    this.sourcesService.previewIgnoreFiles(selection).subscribe({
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

  /** Exactly the counted documents, even if the selection was a filter. */
  start() {
    this.busy.set(true)
    this.sourcesService.ignoreFiles(this.plan().documents).subscribe({
      next: ({ count }) => {
        this.activeModal.close(count)
        // The list reloads itself once the documents are gone
        this.list.selectNone()
        this.toastService.showInfo(
          $localize`:@@sources.ignoreFiles.done:Files that are ignored from now on: ${count}:count:. Their documents are moved to the trash.`
        )
      },
      error: (e) => {
        this.busy.set(false)
        this.toastService.showError(
          $localize`:@@sources.problems.ignoreFailed:The files could not be ignored.`,
          e
        )
      },
    })
  }
}
