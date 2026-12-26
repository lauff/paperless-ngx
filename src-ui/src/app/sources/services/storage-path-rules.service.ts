import { Injectable, inject } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { StoragePathChecksDialogComponent } from '../components/storage-path-checks-dialog/storage-path-checks-dialog.component'

const ALL_DOCUMENTS: DocumentSelectionQuery = { all: true, filters: {} }

/** Checking documents again after the rules changed, or on request (#214). */
@Injectable({ providedIn: 'root' })
export class StoragePathRulesService {
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)

  /** Shows which documents get another storage path, and asks. */
  openChecksDialog(
    selection: DocumentSelectionQuery = ALL_DOCUMENTS,
    includeFixed = false
  ) {
    const modal = this.modalService.open(StoragePathChecksDialogComponent, {
      backdrop: 'static',
      size: 'xl',
      scrollable: true,
    })
    modal.componentInstance.load(selection, includeFixed)
  }

  /** Changing the rules moves nothing by itself. */
  offerCheck() {
    this.toastService.show({
      content: $localize`:@@sources.rule.changed:The rules were changed. Documents follow with their next change.`,
      delay: 15000,
      actionName: $localize`:@@sources.rule.checkAgain:Check documents again`,
      action: () => this.openChecksDialog(),
    })
  }
}
