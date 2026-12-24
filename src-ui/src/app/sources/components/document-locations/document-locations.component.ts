import {
  Component,
  computed,
  effect,
  inject,
  input,
  signal,
} from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { Observable } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { PermissionsService } from 'src/app/services/permissions.service'
import { ToastService } from 'src/app/services/toast.service'
import {
  DeletedFile,
  DocumentLocation,
  DocumentSources,
  FileOperation,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/**
 * Where the original of a document lives: its file in a source, with a link to
 * open it there and an action to ignore it. Also what is planned for the file:
 * uploading, renaming or moving it, and why that waits or is not possible.
 * Embedded in the document detail; renders nothing for other documents
 * stored by paperless.
 */
@Component({
  selector: 'pngx-sources-document-locations',
  templateUrl: './document-locations.component.html',
  imports: [BootstrapIconComponent],
})
export class DocumentLocationsComponent {
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)
  readonly permissionsService = inject(PermissionsService)

  readonly documentId = input<number | undefined>(undefined)
  readonly sources = signal<DocumentSources | null>(null)
  /** Null if there is nothing (more) to say about the file. */
  readonly operation = computed<FileOperation | null>(() => {
    const operation = this.sources()?.file_operation
    return operation && operation.status !== 'done' ? operation : null
  })
  readonly retrying = signal(false)

  constructor() {
    effect(() => {
      const id = this.documentId()
      this.sources.set(null)
      if (id) this.load(id)
    })
  }

  load(id: number) {
    this.sourcesService.documentSources(id).subscribe({
      next: (sources) => {
        if (this.documentId() === id) this.sources.set(sources)
      },
      // Not external, not permitted or sources not installed: show nothing
      error: () => this.sources.set(null),
    })
  }

  openLabel(location: DocumentLocation): string {
    return location.adapter_type === 'onedrive'
      ? $localize`:@@sources.locations.openOneDrive:Open in OneDrive`
      : $localize`:@@sources.locations.open:Open in source`
  }

  statusLabel(operation: FileOperation): string {
    switch (operation.status) {
      case 'waiting':
      case 'confirm':
        return $localize`:@@sources.operation.waiting:waiting`
      case 'collected':
      case 'queued':
        return $localize`:@@sources.operation.planned:planned`
      case 'running':
        return $localize`:@@sources.operation.running:running`
      case 'refused':
        return $localize`:@@sources.operation.refused:only in Paperless`
      default:
        return $localize`:@@sources.operation.failed:not possible`
    }
  }

  statusClass(operation: FileOperation): string {
    switch (operation.status) {
      case 'failed':
        return 'text-bg-danger'
      case 'waiting':
      case 'confirm':
      case 'refused':
        return 'text-bg-secondary'
      default:
        return 'text-bg-info'
    }
  }

  hint(operation: FileOperation): string {
    switch (operation.status) {
      case 'waiting':
        return operation.kind === 'upload'
          ? $localize`:@@sources.operation.hintInboxUpload:The file is stored in the source as soon as no inbox tag is left. The storage path decides the target.`
          : $localize`:@@sources.operation.hintInbox:The file is renamed or moved as soon as no inbox tag is left.`
      case 'confirm':
        return $localize`:@@sources.operation.hintConfirm:Many files are affected. An administrator has to confirm the change on the Sources page.`
      case 'collected':
        return operation.cause === 'indexing'
          ? $localize`:@@sources.operation.hintIndexing:The file is moved when all files of the source are indexed.`
          : ''
      case 'refused':
        return operation.kind === 'upload'
          ? $localize`:@@sources.operation.hintRefusedUpload:The file stays in Paperless.`
          : $localize`:@@sources.operation.hintRefused:The change applies in Paperless only. The file in the source keeps its name and place.`
      default:
        return ''
    }
  }

  deletedHint(file: DeletedFile): string {
    if (file.status !== 'failed') return file.error
    switch (file.place) {
      case 'recycle_bin':
        return $localize`:@@sources.deleted.byHand:The file is in the recycle bin of its source and has to be restored there. Paperless then connects it to this document again.`
      case 'gone':
        return $localize`:@@sources.deleted.gone:The file was deleted for good. Text and metadata of the document are kept.`
      default:
        return file.error
    }
  }

  retryDeleted() {
    this.retryWith((id) => this.sourcesService.retryDeletedFile(id))
  }

  retry() {
    this.retryWith((id) => this.sourcesService.retryFileOperation(id))
  }

  private retryWith(start: (id: number) => Observable<unknown>) {
    const id = this.documentId()
    if (!id) return
    this.retrying.set(true)
    start(id).subscribe({
      next: () => {
        this.retrying.set(false)
        this.load(id)
      },
      error: (e) => {
        this.retrying.set(false)
        this.toastService.showError(
          $localize`:@@sources.operation.retryFailed:The operation could not be started again.`,
          e
        )
      },
    })
  }

  ignore(location: DocumentLocation) {
    const modal = this.modalService.open(ConfirmDialogComponent, {
      backdrop: 'static',
    })
    modal.componentInstance.title = $localize`:@@sources.locations.ignoreTitle:Ignore file`
    modal.componentInstance.messageBold = $localize`:@@sources.locations.ignoreBold:Stop indexing ${location.path}:path:?`
    modal.componentInstance.message = $localize`:@@sources.locations.ignoreMessage:The file itself stays untouched. It can be re-included on the sources page.`
    modal.componentInstance.btnCaption = $localize`:@@sources.locations.ignore:Ignore`
    modal.componentInstance.confirmClicked.subscribe(() => {
      modal.componentInstance.buttonsEnabled.set(false)
      this.sourcesService
        .ignore({
          drive: location.drive,
          external_id: location.external_id,
          path: location.path,
        })
        .subscribe({
          next: () => {
            modal.close()
            this.toastService.showInfo(
              $localize`:@@sources.locations.ignored:${location.path}:path: is ignored from the next sync on.`
            )
            this.load(this.documentId())
          },
          error: (e) => {
            modal.componentInstance.buttonsEnabled.set(true)
            this.toastService.showError(
              $localize`:@@sources.locations.ignoreFailed:The file could not be ignored.`,
              e
            )
          },
        })
    })
  }
}
