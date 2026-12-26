import { NgClass, NgTemplateOutlet } from '@angular/common'
import { Component, inject } from '@angular/core'
import { FormsModule, ReactiveFormsModule } from '@angular/forms'
import { RouterModule } from '@angular/router'
import {
  NgbDropdownModule,
  NgbPaginationModule,
} from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { StoragePathEditDialogComponent } from 'src/app/components/common/edit-dialog/storage-path-edit-dialog/storage-path-edit-dialog.component'
import { FILTER_HAS_STORAGE_PATH_ANY } from 'src/app/data/filter-rule-type'
import { StoragePath } from 'src/app/data/storage-path'
import { IfPermissionsDirective } from 'src/app/directives/if-permissions.directive'
import { SortableDirective } from 'src/app/directives/sortable.directive'
import { PermissionType } from 'src/app/services/permissions.service'
import { StoragePathService } from 'src/app/services/rest/storage-path.service'
import { StorageLocationsService } from 'src/app/sources/services/storage-locations.service' // FORK(sources)
import { ManagementListComponent } from '../management-list.component'

@Component({
  selector: 'pngx-storage-path-list',
  templateUrl: './../management-list.component.html',
  styleUrls: ['./../management-list.component.scss'],
  imports: [
    SortableDirective,
    IfPermissionsDirective,
    FormsModule,
    ReactiveFormsModule,
    RouterModule,
    NgClass,
    NgTemplateOutlet,
    NgbDropdownModule,
    NgbPaginationModule,
    BootstrapIconComponent,
  ],
})
export class StoragePathListComponent extends ManagementListComponent<StoragePath> {
  // FORK(sources): begin, the rule says more than the matching fields
  private readonly locations = inject(StorageLocationsService)

  override getMatching(object: StoragePath) {
    return this.locations.rule(object.id) || super.getMatching(object)
  }
  // FORK(sources): end

  constructor() {
    super()
    this.service = inject(StoragePathService)
    this.editDialogComponent = StoragePathEditDialogComponent
    this.filterRuleType = FILTER_HAS_STORAGE_PATH_ANY
    this.typeName = $localize`storage path`
    this.typeNamePlural = $localize`storage paths`
    this.permissionType = PermissionType.StoragePath
    // FORK(sources): begin, where the files go
    const locations = this.locations
    locations.load()
    // FORK(sources): end
    this.extraColumns = [
      {
        key: 'path',
        name: $localize`Path`,
        hideOnMobile: true,
        monospace: true,
        valueFn: (c: StoragePath) => {
          return `${c.path?.slice(0, 49)}${c.path?.length > 50 ? '...' : ''}`
        },
      },
      // FORK(sources): begin, where the files go
      {
        key: 'storage_location',
        name: $localize`:@@sources.location.title:Storage location`,
        hideOnMobile: true,
        valueFn: (c: StoragePath) => locations.label(c.id),
      },
      // FORK(sources): end
    ]
  }

  getDeleteMessage(object: StoragePath) {
    return $localize`Do you really want to delete the storage path "${object.name}"?`
  }
}
