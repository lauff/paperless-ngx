import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing'
import { TestBed } from '@angular/core/testing'
import { environment } from 'src/environments/environment'
import { WindowsAgentService } from './windows-agent.service'

const base = `${environment.apiBaseUrl}sources/agent/`

describe('WindowsAgentService', () => {
  let service: WindowsAgentService
  let http: HttpTestingController

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(WindowsAgentService)
    http = TestBed.inject(HttpTestingController)
  })

  afterEach(() => http.verify())

  it('creates and polls pairing codes', () => {
    service.createPairingCode().subscribe()
    let req = http.expectOne(`${base}pairing-codes/`)
    expect(req.request.method).toBe('POST')
    req.flush({})
    service.getPairingCode(4).subscribe()
    req = http.expectOne(`${base}pairing-codes/4/`)
    expect(req.request.method).toBe('GET')
    req.flush({})
  })

  it('lists, renames and revokes devices', () => {
    service.listDevices().subscribe()
    http.expectOne(`${base}devices/`).flush([])
    service.renameDevice(2, 'Office PC').subscribe()
    let req = http.expectOne(`${base}devices/2/`)
    expect(req.request.method).toBe('PATCH')
    expect(req.request.body).toEqual({ name: 'Office PC' })
    req.flush({})
    service.revokeDevice(2).subscribe()
    req = http.expectOne(`${base}devices/2/revoke/`)
    expect(req.request.method).toBe('POST')
    req.flush({})
  })

  it('enables and disables shares', () => {
    service.enableShare(5).subscribe()
    let req = http.expectOne(`${base}shares/5/enable/`)
    expect(req.request.method).toBe('POST')
    expect(req.request.body).toEqual({})
    req.flush({})
    service
      .enableShare(5, { rules: [{ kind: 'include', expression: '**' }] })
      .subscribe()
    req = http.expectOne(`${base}shares/5/enable/`)
    expect(req.request.body.rules).toHaveLength(1)
    req.flush({})
    service.disableShare(5).subscribe()
    req = http.expectOne(`${base}shares/5/disable/`)
    expect(req.request.method).toBe('POST')
    req.flush({})
  })
})
