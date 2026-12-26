import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing'
import { TestBed } from '@angular/core/testing'
import { environment } from 'src/environments/environment'
import { LocatedStoragePathService } from './located-storage-path.service'
import { StorageLocationsService } from './storage-locations.service'
import { StoragePathRulesService } from './storage-path-rules.service'

const base = environment.apiBaseUrl
const path = { id: 5, name: 'Invoices', path: 'Invoices/{{ title }}' } as any

describe('LocatedStoragePathService', () => {
  let http: HttpTestingController
  let service: LocatedStoragePathService
  let locations: StorageLocationsService

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    http = TestBed.inject(HttpTestingController)
    service = TestBed.inject(LocatedStoragePathService)
    locations = TestBed.inject(StorageLocationsService)
  })

  const flushTargets = (storage_paths: object[] = []) =>
    http
      .expectOne(`${base}sources/storage-paths/`)
      .flush({ storage_paths, drives: [] })

  it('saves path and location together, then the rest', () => {
    const done = jest.fn()
    service
      .update({ ...path, storage_location: { location: 'source', drive: 3 } })
      .subscribe(done)
    http.expectNone(`${base}storage_paths/5/`)
    const location = http.expectOne(`${base}sources/storage-paths/5/`)
    expect(location.request.body).toEqual({
      path: 'Invoices/{{ title }}',
      location: 'source',
      drive: 3,
    })
    location.flush({})
    const update = http.expectOne(`${base}storage_paths/5/`)
    expect(update.request.body).toEqual(path)
    update.flush(path)
    expect(done).toHaveBeenCalledWith(path)
    flushTargets([
      { id: 5, location: 'source', drive: 3, drive_name: 'Business' },
      { id: 6, location: 'paperless' },
    ])
    expect(locations.label(5)).toBe('Business')
    expect(locations.label(6)).toBe('Paperless')
    expect(locations.label(7)).toBe('Current location')
  })

  it('leaves the storage path alone if the location is refused', () => {
    const failed = jest.fn()
    service
      .update({ ...path, storage_location: { location: 'source', drive: 3 } })
      .subscribe({ error: failed })
    http
      .expectOne(`${base}sources/storage-paths/5/`)
      .flush({ drive: ['No'] }, { status: 400, statusText: 'Bad Request' })
    http.expectNone(`${base}storage_paths/5/`)
    expect(failed.mock.calls[0][0].error).toEqual({ drive: ['No'] })
  })

  it('uses only the upstream endpoint without a changed location', () => {
    service.update({ ...path, storage_location: null }).subscribe()
    http.expectOne(`${base}storage_paths/5/`).flush(path)
    flushTargets()
    service.create({ ...path, storage_location: null }).subscribe()
    http.expectOne(`${base}storage_paths/`).flush(path)
    flushTargets()
    http.verify()
  })

  it('saves the rule, and never the fields derived from it', () => {
    const offer = jest.spyOn(TestBed.inject(StoragePathRulesService), 'offerCheck')
    const old = { matching_algorithm: 6, match: '', is_insensitive: true }
    const rule = { enabled: false }
    service.update({ ...path, ...old, assignment_rule: rule }).subscribe()
    const change = http.expectOne(`${base}sources/storage-paths/5/`)
    expect(change.request.body).toEqual({ rule })
    change.flush({})
    const update = http.expectOne(`${base}storage_paths/5/`)
    expect(update.request.body).toEqual(path)
    update.flush(path)
    flushTargets([
      { id: 5, rule: { enabled: false, filter: {} } },
      { id: 6 },
    ])
    expect(locations.rule(5)).toBe('Not automatically')
    expect(locations.rule(6)).toBe('')
    expect(offer).toHaveBeenCalledTimes(1)

    // unchanged
    service.update({ ...path, ...old, assignment_rule: {} }).subscribe()
    const unchanged = http.expectOne(`${base}storage_paths/5/`)
    expect(unchanged.request.body).toEqual(path)
    unchanged.flush(path)
    flushTargets()
    // no access to the rule
    service.update({ ...path, ...old, assignment_rule: null }).subscribe()
    const upstream = http.expectOne(`${base}storage_paths/5/`)
    expect(upstream.request.body).toEqual({ ...path, ...old })
    upstream.flush(path)
    flushTargets()
    expect(offer).toHaveBeenCalledTimes(1)
  })

  it('sets the location of a new storage path', () => {
    const done = jest.fn()
    service
      .create({ ...path, storage_location: { location: 'source', drive: 3 } })
      .subscribe(done)
    const create = http.expectOne(`${base}storage_paths/`)
    expect(create.request.body).toEqual(path)
    create.flush({ ...path, id: 9 })
    const location = http.expectOne(`${base}sources/storage-paths/9/`)
    expect(location.request.body).toEqual({ location: 'source', drive: 3 })
    location.flush({})
    expect(done).toHaveBeenCalledWith({ ...path, id: 9 })
    flushTargets()
  })

  it.each([204, 500])(
    'takes a new storage path back if its location is refused (%s)',
    (status) => {
      const failed = jest.fn()
      service
        .create({ ...path, storage_location: { location: 'source', drive: 3 } })
        .subscribe({ error: failed })
      http.expectOne(`${base}storage_paths/`).flush({ ...path, id: 9 })
      http
        .expectOne(`${base}sources/storage-paths/9/`)
        .flush({ drive: ['No'] }, { status: 400, statusText: 'Bad Request' })
      const remove = http.expectOne(`${base}storage_paths/9/`)
      expect(remove.request.method).toBe('DELETE')
      remove.flush(null, { status, statusText: 'x' })
      expect(failed.mock.calls[0][0].error).toEqual({ drive: ['No'] })
    }
  )

  it('shows no locations without access', () => {
    locations.load()
    http
      .expectOne(`${base}sources/storage-paths/`)
      .flush(null, { status: 403, statusText: 'Forbidden' })
    expect(locations.label(5)).toBe('')
  })
})
