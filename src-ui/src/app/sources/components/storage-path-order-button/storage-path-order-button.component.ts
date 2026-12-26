import { Component, inject } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import {
  PermissionAction,
  PermissionType,
  PermissionsService,
} from 'src/app/services/permissions.service'
import { StoragePathOrderDialogComponent } from '../storage-path-order-dialog/storage-path-order-dialog.component'

/** Opens the order of the storage paths (#214), above their list. */
@Component({
  selector: 'pngx-sources-storage-path-order-button',
  template: `@if (permitted) {
    <button
      type="button"
      class="btn btn-sm btn-outline-primary storage-path-order"
      (click)="open()"
    >
      <pngx-bs-icon name="arrow-down-up" class="me-1"></pngx-bs-icon
      ><ng-container i18n="@@sources.order.button">Order</ng-container>
    </button>
  }`,
  imports: [BootstrapIconComponent],
})
export class StoragePathOrderButtonComponent {
  private readonly modalService = inject(NgbModal)
  readonly permitted = inject(PermissionsService).currentUserCan(
    PermissionAction.Change,
    PermissionType.StoragePath
  )

  open() {
    this.modalService.open(StoragePathOrderDialogComponent, {
      backdrop: 'static',
      scrollable: true,
    })
  }
}
