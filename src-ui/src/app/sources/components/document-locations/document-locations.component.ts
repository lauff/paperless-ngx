import { Component, effect, inject, input, signal } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { PermissionsService } from 'src/app/services/permissions.service'
import { ToastService } from 'src/app/services/toast.service'
import { DocumentLocation, DocumentSources } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/**
 * Where the original of a document lives: all its locations in sources, with
 * a link to open each in the source and an action to ignore a file. For new
 * uploads it shows the upload to the source (target preview, state, approval).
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
  readonly approving = signal(false)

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

  uploadPending(): boolean {
    const upload = this.sources()?.upload
    return !!upload && upload.status !== 'done'
  }

  canApprove(): boolean {
    const upload = this.sources()?.upload
    if (!upload) return false
    return (
      upload.status === 'failed' ||
      (upload.status === 'waiting' && !upload.approved && !!upload.target)
    )
  }

  approveUpload() {
    const id = this.documentId()
    if (!id) return
    this.approving.set(true)
    this.sourcesService.approveUpload(id).subscribe({
      next: () => {
        this.approving.set(false)
        this.toastService.showInfo(
          $localize`:@@sources.upload.approved:The upload to the source has been started.`
        )
        this.load(id)
      },
      error: (e) => {
        this.approving.set(false)
        this.toastService.showError(
          $localize`:@@sources.upload.approveFailed:The upload could not be started.`,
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
