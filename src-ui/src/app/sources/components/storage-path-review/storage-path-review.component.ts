import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { ToastService } from 'src/app/services/toast.service'
import {
  StoragePathTarget,
  StoragePathTargetUpdate,
  StoragePathTargets,
  locationLabel,
} from '../../data/storage-location'
import { SourcesService } from '../../services/sources.service'

/**
 * Storage paths that started with a source's short name before the update to
 * storage locations (#187): converted ones for information, others to decide.
 * Renders nothing once all are settled.
 */
@Component({
  selector: 'pngx-sources-storage-path-review',
  templateUrl: './storage-path-review.component.html',
})
export class StoragePathReviewComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  private readonly data = signal<StoragePathTargets>({
    storage_paths: [],
    drives: [],
  })
  readonly saving = signal(false)
  readonly entries = computed(() =>
    this.data().storage_paths.filter((entry) => entry.review)
  )
  readonly locationLabel = locationLabel

  ngOnInit() {
    this.sourcesService.storagePathTargets().subscribe({
      next: (data) => this.data.set(data),
      error: () => {},
    })
  }

  driveName(id: number): string {
    return this.data().drives.find((drive) => drive.id === id)?.name ?? ''
  }

  convert(entry: StoragePathTarget) {
    this.save(entry, {
      path: entry.suggested_path,
      location: 'source',
      drive: entry.suggested_drive,
    })
  }

  keep(entry: StoragePathTarget) {
    this.save(entry, {})
  }

  private save(entry: StoragePathTarget, changes: StoragePathTargetUpdate) {
    this.saving.set(true)
    this.sourcesService.updateStoragePathTarget(entry.id, changes).subscribe({
      next: (saved) => {
        this.saving.set(false)
        this.data.update((data) => ({
          ...data,
          storage_paths: data.storage_paths.map((other) =>
            other.id === saved.id ? saved : other
          ),
        }))
      },
      error: (e) => {
        this.saving.set(false)
        this.toastService.showError(
          $localize`:@@sources.page.updateFailed:Saving failed.`,
          e
        )
      },
    })
  }
}
