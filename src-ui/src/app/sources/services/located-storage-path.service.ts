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
import {
  StorageLocationChange,
  StoragePathTargetUpdate,
} from '../data/storage-location'
import { StoragePathRuleChange } from '../data/storage-path-rule'
import { SourcesService } from './sources.service'
import { StorageLocationsService } from './storage-locations.service'
import { StoragePathRulesService } from './storage-path-rules.service'

/**
 * What the storage path dialog submits. ``null``: the location is unchanged,
 * the user has no access to the rule.
 */
export type LocatedStoragePath = StoragePath & {
  storage_location?: StorageLocationChange | null
  assignment_rule?: StoragePathRuleChange | null
}

/**
 * Storage paths together with their storage location (#187) and rule (#214),
 * which live in the fork's own endpoint. Path and location of an existing
 * storage path are sent there together, so that files never move because of
 * only one of them.
 */
@Injectable({ providedIn: 'root' })
export class LocatedStoragePathService extends StoragePathService {
  private readonly storagePaths = inject(StoragePathService)
  private readonly sourcesService = inject(SourcesService)
  private readonly locations = inject(StorageLocationsService)
  private readonly rules = inject(StoragePathRulesService)

  override create(object: LocatedStoragePath): Observable<StoragePath> {
    const { storagePath, change, rule } = split(object)
    return this.storagePaths.create(storagePath).pipe(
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
      tap(() => this.saved(rule))
    )
  }

  override update(object: LocatedStoragePath): Observable<StoragePath> {
    const { storagePath, change, rule } = split(object)
    const located = change
      ? this.sourcesService.updateStoragePathTarget(object.id, {
          ...(object.storage_location ? { path: object.path } : {}),
          ...change,
        })
      : of(null)
    return located.pipe(
      concatMap(() => this.storagePaths.update(storagePath)),
      tap(() => this.saved(rule))
    )
  }

  private saved(rule: StoragePathRuleChange | undefined) {
    this.locations.load()
    if (rule) this.rules.offerCheck()
  }
}

function split(object: LocatedStoragePath) {
  const { storage_location, assignment_rule, ...storagePath } = object
  const rule =
    assignment_rule && Object.keys(assignment_rule).length
      ? assignment_rule
      : undefined
  if (assignment_rule) {
    // The server derives them from the rule. Old values would change it back.
    delete storagePath.matching_algorithm
    delete storagePath.match
    delete storagePath.is_insensitive
  }
  const change: StoragePathTargetUpdate = {
    ...(storage_location ?? {}),
    ...(rule ? { rule } : {}),
  }
  return {
    storagePath: storagePath as StoragePath,
    change: Object.keys(change).length ? change : null,
    rule,
  }
}
