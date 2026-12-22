import {
  Component,
  EventEmitter,
  OnInit,
  Output,
  computed,
  inject,
  signal,
} from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { ToastService } from 'src/app/services/toast.service'
import { RemovalSummary, RemovalTarget } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/**
 * Confirms removing a source, or an account or Windows PC with all its
 * sources. Shows how many documents exist only there and offers to delete
 * them as well (off by default, #163).
 */
@Component({
  selector: 'pngx-sources-remove-source-dialog',
  templateUrl: './remove-source-dialog.component.html',
})
export class RemoveSourceDialogComponent implements OnInit {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  readonly target = signal<RemovalTarget>(null)
  readonly title = signal('')
  readonly question = signal('')

  /** Removed, or the removal with documents has started. */
  @Output() removed = new EventEmitter<void>()

  readonly summary = signal<RemovalSummary | null>(null)
  readonly summaryFailed = signal(false)
  readonly deleteDocuments = signal(false)
  readonly saving = signal(false)

  readonly kept = computed(() => {
    const summary = this.summary()
    return summary ? summary.documents_elsewhere + summary.documents_stored : 0
  })

  ngOnInit() {
    this.sourcesService.removalSummary(this.target()).subscribe({
      next: (summary) => this.summary.set(summary),
      error: () => this.summaryFailed.set(true),
    })
  }

  confirm() {
    if (this.saving()) return
    const { name } = this.target()
    const withDocuments = this.deleteDocuments()
    this.saving.set(true)
    this.sourcesService.remove(this.target(), withDocuments).subscribe({
      next: () => {
        if (withDocuments) {
          this.toastService.showInfo(
            $localize`:@@sources.remove.started:"${name}:name:" and its documents are being removed in the background.`
          )
        }
        this.activeModal.close()
        this.removed.emit()
      },
      error: (e) => {
        this.saving.set(false)
        this.toastService.showError(
          $localize`:@@sources.page.deleteFailed:Removing failed.`,
          e
        )
      },
    })
  }
}
