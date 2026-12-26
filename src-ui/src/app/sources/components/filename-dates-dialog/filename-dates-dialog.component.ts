import { Component, computed, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { FilenameDatesPlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const DATES_PAGE_SIZE = 50

/**
 * "Date created from file name" for existing documents (#212): lists old and
 * new dates and what happens to the files, before anything is changed. Dates
 * that were changed later are only included on request.
 */
@Component({
  selector: 'pngx-sources-filename-dates-dialog',
  templateUrl: './filename-dates-dialog.component.html',
  imports: [BootstrapIconComponent, CustomDatePipe],
})
export class FilenameDatesDialogComponent {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  readonly plan = signal<FilenameDatesPlan | null>(null)
  readonly error = signal(false)
  readonly busy = signal(false)
  readonly includeChanged = signal(false)
  private readonly limit = signal(DATES_PAGE_SIZE)

  readonly chosen = computed(
    () =>
      this.plan()?.changes.filter(
        (c) => this.includeChanged() || !c.changed_later
      ) ?? []
  )
  readonly shown = computed(() => this.chosen().slice(0, this.limit()))
  readonly changedLater = computed(
    () => this.plan()?.changes.filter((c) => c.changed_later).length ?? 0
  )
  readonly moves = computed(
    () => this.chosen().filter((c) => c.new_path).length
  )
  readonly needsConfirmation = computed(() => {
    const limit = this.plan()?.limit ?? 0
    return limit > 0 && this.moves() > limit
  })

  load(selection: DocumentSelectionQuery) {
    this.sourcesService.previewFilenameDates(selection).subscribe({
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

  showMore() {
    this.limit.update((n) => n + DATES_PAGE_SIZE)
  }

  /** Exactly the listed documents, even if the selection was a filter. */
  start() {
    this.busy.set(true)
    this.sourcesService
      .setFilenameDates(
        this.chosen().map((c) => c.document),
        this.includeChanged()
      )
      .subscribe({
        next: ({ count }) => {
          this.activeModal.close(count)
          this.toastService.showInfo(
            $localize`:@@sources.dates.done:Documents with a corrected date: ${count}:count:`
          )
        },
        error: (e) => {
          this.busy.set(false)
          this.toastService.showError(
            $localize`:@@sources.dates.failed:The dates could not be set.`,
            e
          )
        },
      })
  }
}
