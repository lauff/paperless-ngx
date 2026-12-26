import { Injectable, computed, inject, signal } from '@angular/core'
import {
  StorageLocationOption,
  StoragePathTarget,
  locationLabel,
} from '../data/storage-location'
import { ruleSummary } from '../data/storage-path-rule'
import { SourcesService } from './sources.service'

/** Storage locations of all storage paths, for the storage path list. */
@Injectable({ providedIn: 'root' })
export class StorageLocationsService {
  private readonly sourcesService = inject(SourcesService)

  readonly loaded = signal(false)
  readonly targets = signal<StoragePathTarget[]>([])
  readonly drives = signal<StorageLocationOption[]>([])

  private readonly byId = computed(
    () => new Map(this.targets().map((target) => [target.id, target]))
  )

  load() {
    this.sourcesService.storagePathTargets().subscribe({
      next: ({ storage_paths, drives }) => {
        this.targets.set(storage_paths)
        this.drives.set(drives)
        this.loaded.set(true)
      },
      // not permitted: the list and the dialog do without
      error: () => this.loaded.set(false),
    })
  }

  target(id: number): StoragePathTarget | undefined {
    return this.byId().get(id)
  }

  /** The rule in short; empty without access to it (#214). */
  rule(id: number): string {
    const rule = this.loaded() ? this.target(id)?.rule : undefined
    return rule ? ruleSummary(rule) : ''
  }

  label(id: number): string {
    return this.loaded() ? locationLabel(this.target(id)) : ''
  }
}
