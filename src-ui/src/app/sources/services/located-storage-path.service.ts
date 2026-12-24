import { Injectable, inject } from '@angular/core'
import {
  Observable,
  catchError,
  concatMap,
  map,
  of,
  switchMap,
  tap,
  throwError,
} from 'rxjs'
import { StoragePath } from 'src/app/data/storage-path'
import { StoragePathService } from 'src/app/services/rest/storage-path.service'
import { StorageLocationChange } from '../data/storage-location'
import { SourcesService } from './sources.service'
import { StorageLocationsService } from './storage-locations.service'

/** What the storage path dialog submits: ``null`` = location unchanged. */
export type LocatedStoragePath = StoragePath & {
  storage_location?: StorageLocationChange | null
}

/**
 * Storage paths together with their storage location (#187), which lives in
 * the fork's own endpoint. Path and location of an existing storage path are
 * sent there together, so that files never move because of only one of them.
 */
@Injectable({ providedIn: 'root' })
export class LocatedStoragePathService extends StoragePathService {
  private readonly storagePaths = inject(StoragePathService)
  private readonly sourcesService = inject(SourcesService)
  private readonly locations = inject(StorageLocationsService)

  override create(object: LocatedStoragePath): Observable<StoragePath> {
    const { storage_location: change, ...storagePath } = object
    return this.storagePaths.create(storagePath as StoragePath).pipe(
      concatMap((created) => {
        if (!change) return of(created)
        return this.sourcesService
          .updateStoragePathTarget(created.id, change)
          .pipe(
            map(() => created),
            // nothing half-finished: saving again starts over
            catchError((error) =>
              this.storagePaths.delete(created).pipe(
                catchError(() => of(null)),
                switchMap(() => throwError(() => error))
              )
            )
          )
      }),
      tap(() => this.locations.load())
    )
  }

  override update(object: LocatedStoragePath): Observable<StoragePath> {
    const { storage_location: change, ...storagePath } = object
    const located = change
      ? this.sourcesService.updateStoragePathTarget(object.id, {
          path: object.path,
          ...change,
        })
      : of(null)
    return located.pipe(
      concatMap(() => this.storagePaths.update(storagePath as StoragePath)),
      tap(() => this.locations.load())
    )
  }
}
