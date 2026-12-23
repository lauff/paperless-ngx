import { TestBed } from '@angular/core/testing'
import { Route, UrlSegment } from '@angular/router'
import { of, throwError } from 'rxjs'
import { PermissionsService } from 'src/app/services/permissions.service'
import { SettingsService } from 'src/app/services/settings.service'
import { SOURCES_ROUTES } from '../sources.routes'
import { SourcesAccessService } from './sources-access.service'
import { SourcesService } from './sources.service'

describe('SourcesAccessService', () => {
  const status = jest.fn()

  function create(user: object | null, admin = false, superuser = false) {
    TestBed.configureTestingModule({
      providers: [
        {
          provide: PermissionsService,
          useValue: { isAdmin: () => admin, isSuperUser: () => superuser },
        },
        { provide: SettingsService, useValue: { currentUser: user } },
        { provide: SourcesService, useValue: { status } },
      ],
    })
    return TestBed.inject(SourcesAccessService)
  }

  const fullPage = () =>
    TestBed.runInInjectionContext(() =>
      (SOURCES_ROUTES[0].canMatch[0] as (r: Route, s: UrlSegment[]) => boolean)(
        SOURCES_ROUTES[0],
        []
      )
    )

  beforeEach(() => status.mockReset())

  it('gives admins and superusers the full page without a request', () => {
    expect(create({}, true).pageVisible()).toBe(true)
    expect(fullPage()).toBe(true)
    TestBed.resetTestingModule()
    expect(create({}, false, true).pageVisible()).toBe(true)
    expect(fullPage()).toBe(true)
    expect(status).not.toHaveBeenCalled()
  })

  it('shows the page to owners of a source only', () => {
    status.mockReturnValue(of({ enabled: true, has_sources: true, drives: [] }))
    expect(create({}).pageVisible()).toBe(true)
    expect(fullPage()).toBe(false)
    TestBed.resetTestingModule()
    status.mockReturnValue(
      of({ enabled: true, has_sources: false, drives: [] })
    )
    expect(create({}).pageVisible()).toBe(false)
  })

  it('stays hidden on errors and without a user', () => {
    status.mockReturnValue(throwError(() => new Error('no')))
    expect(create({}).pageVisible()).toBe(false)
    TestBed.resetTestingModule()
    status.mockReset()
    expect(create(null).pageVisible()).toBe(false)
    expect(status).not.toHaveBeenCalled()
  })
})
