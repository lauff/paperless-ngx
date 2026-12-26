import {
  CdkDragDrop,
  DragDropModule,
  moveItemInArray,
} from '@angular/cdk/drag-drop'
import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ToastService } from 'src/app/services/toast.service'
import { StoragePathTarget } from '../../data/storage-location'
import {
  inOrder,
  ruleSummary,
  unreachable,
} from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'
import { StorageLocationsService } from '../../services/storage-locations.service'
import { StoragePathRulesService } from '../../services/storage-path-rules.service'

/** The order in which the rules of the storage paths are checked (#214). */
@Component({
  selector: 'pngx-sources-storage-path-order-dialog',
  templateUrl: './storage-path-order-dialog.component.html',
  imports: [BootstrapIconComponent, DragDropModule],
})
export class StoragePathOrderDialogComponent implements OnInit {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly locations = inject(StorageLocationsService)
  private readonly rules = inject(StoragePathRulesService)
  private readonly toastService = inject(ToastService)

  readonly targets = signal<StoragePathTarget[] | null>(null)
  readonly error = signal(false)
  readonly busy = signal(false)
  readonly changed = signal(false)
  readonly unreachable = computed(() => unreachable(this.targets() ?? []))
  readonly summary = ruleSummary

  ngOnInit() {
    this.sourcesService.storagePathTargets().subscribe({
      next: ({ storage_paths }) => this.targets.set(inOrder(storage_paths)),
      error: () => this.error.set(true),
    })
  }

  drop(event: CdkDragDrop<unknown>) {
    this.move(event.previousIndex, event.currentIndex)
  }

  move(from: number, to: number) {
    if (from === to) return
    this.targets.update((targets) => {
      const moved = [...targets]
      moveItemInArray(moved, from, to)
      return moved
    })
    this.changed.set(true)
  }

  save() {
    this.busy.set(true)
    this.sourcesService
      .orderStoragePaths(this.targets().map((target) => target.id))
      .subscribe({
        next: () => {
          this.activeModal.close()
          this.locations.load()
          this.rules.offerCheck()
        },
        error: (e) => {
          this.busy.set(false)
          this.toastService.showError(
            $localize`:@@sources.order.failed:The order could not be saved.`,
            e
          )
        },
      })
  }
}
