import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { RouterLink } from '@angular/router'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { ToastService } from 'src/app/services/toast.service'
import {
  FileChange,
  FileChangeSelection,
  FileChangeSummary,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const FILE_CHANGES_PAGE_SIZE = 25

/**
 * Large changes that wait for a confirmation before files are renamed or moved
 * in the sources (#191). Shown on the Sources page; renders nothing if there
 * is nothing to decide.
 */
@Component({
  selector: 'pngx-sources-file-changes',
  templateUrl: './file-changes.component.html',
  imports: [BootstrapIconComponent, RouterLink],
})
export class FileChangesComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)

  readonly summary = signal<FileChangeSummary | null>(null)
  readonly open = signal(false)
  readonly changes = signal<FileChange[]>([])
  readonly page = signal(1)
  readonly busy = signal(false)

  readonly total = computed(() => {
    const summary = this.summary()
    return summary ? summary.waiting + summary.collected : 0
  })
  readonly pages = computed(() =>
    Math.max(1, Math.ceil(this.total() / FILE_CHANGES_PAGE_SIZE))
  )

  ngOnInit() {
    this.reload()
  }

  reload() {
    this.sourcesService.fileChangeSummary().subscribe({
      next: (summary) => {
        this.summary.set(summary)
        if (this.open() && this.total()) {
          this.load(Math.min(this.page(), this.pages()))
        }
      },
      error: () => this.summary.set(null),
    })
  }

  toggle() {
    this.open.update((open) => !open)
    if (this.open()) this.load(1)
  }

  load(page: number) {
    this.sourcesService
      .listFileChanges(page, FILE_CHANGES_PAGE_SIZE)
      .subscribe({
        next: (result) => {
          this.changes.set(result.results)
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
    dialog.title = $localize`:@@sources.changes.confirmTitle:Change files in the sources`
    dialog.messageBold = $localize`:@@sources.changes.confirmBold:Rename or move ${this.total()}:count: files?`
    dialog.message = $localize`:@@sources.changes.confirmMessage:No file is overwritten. If a name is taken, a number is added to it.`
    dialog.btnCaption = $localize`:@@sources.changes.confirm:Carry out`
    dialog.confirmClicked.subscribe(() => {
      modal.close()
      this.confirm({ all: true })
    })
  }

  rejectAll() {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    const dialog = modal.componentInstance
    dialog.title = $localize`:@@sources.changes.rejectTitle:Leave files as they are`
    dialog.messageBold = $localize`:@@sources.changes.rejectBold:Leave ${this.total()}:count: files where they are?`
    dialog.message = $localize`:@@sources.changes.rejectMessage:What was changed in Paperless is kept. A file is only renamed or moved after the next change of its document.`
    dialog.btnCaption = $localize`:@@sources.changes.reject:Leave as they are`
    dialog.confirmClicked.subscribe(() => {
      modal.close()
      this.reject({ all: true })
    })
  }

  confirm(selection: FileChangeSelection) {
    this.busy.set(true)
    this.sourcesService.confirmFileChanges(selection).subscribe({
      next: ({ count }) =>
        this.decided(
          $localize`:@@sources.changes.confirmed:Files that are being renamed or moved: ${count}:count:`
        ),
      error: (e) => this.showError(e),
    })
  }

  reject(selection: FileChangeSelection) {
    this.busy.set(true)
    this.sourcesService.rejectFileChanges(selection).subscribe({
      next: ({ count }) =>
        this.decided(
          $localize`:@@sources.changes.rejected:Files that stay as they are: ${count}:count:`
        ),
      error: (e) => this.showError(e),
    })
  }

  private decided(message: string) {
    this.busy.set(false)
    this.toastService.showInfo(message)
    this.reload()
  }

  private showError(e: unknown) {
    this.busy.set(false)
    this.toastService.showError(
      $localize`:@@sources.changes.failed:The changes of files could not be loaded or saved.`,
      e
    )
  }
}
