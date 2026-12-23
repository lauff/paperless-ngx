import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { PermissionsTarget } from '../../data/sources'
import { SourcePermissionsDialogComponent } from './source-permissions-dialog.component'

/** Opens the permissions of an account or source; ``saved`` runs after saving. */
export function openPermissionsDialog(
  modalService: NgbModal,
  target: PermissionsTarget,
  saved: () => void
) {
  const modal = modalService.open(SourcePermissionsDialogComponent, {
    backdrop: 'static',
  })
  const dialog: SourcePermissionsDialogComponent = modal.componentInstance
  dialog.target.set(target)
  dialog.saved.subscribe(saved)
}
