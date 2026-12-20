import { Clipboard } from '@angular/cdk/clipboard'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { PairingCode } from '../../data/windows-agent'
import { WindowsAgentService } from '../../services/windows-agent.service'
import {
  PAIRING_POLL_MS,
  PairWindowsPcDialogComponent,
} from './pair-windows-pc-dialog.component'

function code(overrides: Partial<PairingCode> = {}): PairingCode {
  return {
    id: 7,
    code: 'ABCD-EFGH',
    pair_url: 'https://paperless.test/#pair=ABCD-EFGH',
    expires: new Date(Date.now() + 10 * 60 * 1000).toISOString(),
    used: null,
    device: null,
    ...overrides,
  }
}

describe('PairWindowsPcDialogComponent', () => {
  let fixture: ComponentFixture<PairWindowsPcDialogComponent>
  let component: PairWindowsPcDialogComponent
  let service: WindowsAgentService
  let activeModal: NgbActiveModal

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [PairWindowsPcDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(WindowsAgentService)
    activeModal = TestBed.inject(NgbActiveModal)
  })

  afterEach(() => jest.useRealTimers())

  function create() {
    fixture = TestBed.createComponent(PairWindowsPcDialogComponent)
    component = fixture.componentInstance
    fixture.detectChanges()
  }

  function text(selector: string): string {
    return fixture.debugElement.query(By.css(selector))?.nativeElement
      .textContent
  }

  it('shows the code, the link and a countdown', () => {
    jest.useFakeTimers()
    jest.spyOn(service, 'createPairingCode').mockReturnValue(of(code()))
    jest.spyOn(service, 'getPairingCode').mockReturnValue(of(code()))
    create()
    expect(component.state()).toBe('waiting')
    expect(text('.pairing-code')).toContain('ABCD-EFGH')
    expect(
      fixture.debugElement.query(By.css('.pair-url')).nativeElement.value
    ).toBe('https://paperless.test/#pair=ABCD-EFGH')
    expect(text('.pairing-countdown')).toMatch(/^(10:00|9:5\d)$/)
    expect(
      fixture.debugElement.query(By.css('.pairing-waiting'))
    ).not.toBeNull()
    jest.advanceTimersByTime(PAIRING_POLL_MS)
    expect(service.getPairingCode).toHaveBeenCalledWith(7)
    expect(component.state()).toBe('waiting')
    component.close()
  })

  it('reports the paired device and stops polling', () => {
    jest.useFakeTimers()
    jest.spyOn(service, 'createPairingCode').mockReturnValue(of(code()))
    const poll = jest
      .spyOn(service, 'getPairingCode')
      .mockReturnValueOnce(of(code()))
      .mockReturnValue(
        of(code({ used: '2026-12-20T20:00:00Z', device: 3, code: undefined }))
      )
    create()
    const paired = jest.fn()
    component.paired.subscribe(paired)
    jest.advanceTimersByTime(PAIRING_POLL_MS * 2)
    fixture.detectChanges()
    expect(component.state()).toBe('paired')
    expect(paired).toHaveBeenCalledWith(3)
    expect(fixture.debugElement.query(By.css('.pairing-done'))).not.toBeNull()
    expect(text('.close-dialog')).toContain('Done')
    jest.advanceTimersByTime(PAIRING_POLL_MS * 3)
    expect(poll).toHaveBeenCalledTimes(2)
  })

  it('expires the code and creates a new one on request', () => {
    jest.useFakeTimers()
    const create$ = jest
      .spyOn(service, 'createPairingCode')
      .mockReturnValueOnce(
        of(code({ expires: new Date(Date.now() + 2000).toISOString() }))
      )
      .mockReturnValueOnce(of(code({ id: 8, code: 'JKLM-NPQR' })))
    jest.spyOn(service, 'getPairingCode').mockReturnValue(of(code()))
    create()
    jest.advanceTimersByTime(3000)
    fixture.detectChanges()
    expect(component.state()).toBe('expired')
    expect(component.countdown()).toBe('0:00')
    expect(
      fixture.debugElement.query(By.css('.pairing-expired'))
    ).not.toBeNull()
    expect(
      fixture.debugElement.query(By.css('.copy-code')).nativeElement.disabled
    ).toBe(true)
    fixture.debugElement.query(By.css('.new-code')).nativeElement.click()
    fixture.detectChanges()
    expect(create$).toHaveBeenCalledTimes(2)
    expect(component.state()).toBe('waiting')
    expect(text('.pairing-code')).toContain('JKLM-NPQR')
    component.close()
  })

  it('shows an error when the code cannot be created', () => {
    jest
      .spyOn(service, 'createPairingCode')
      .mockReturnValue(throwError(() => new Error('403')))
    create()
    expect(component.state()).toBe('error')
    expect(fixture.debugElement.query(By.css('.pairing-error'))).not.toBeNull()
    expect(fixture.debugElement.query(By.css('.new-code'))).not.toBeNull()
  })

  it('shows an error when polling fails', () => {
    jest.useFakeTimers()
    jest.spyOn(service, 'createPairingCode').mockReturnValue(of(code()))
    jest
      .spyOn(service, 'getPairingCode')
      .mockReturnValue(throwError(() => new Error('500')))
    create()
    jest.advanceTimersByTime(PAIRING_POLL_MS)
    expect(component.state()).toBe('error')
    jest.advanceTimersByTime(PAIRING_POLL_MS * 2)
    expect(service.getPairingCode).toHaveBeenCalledTimes(1)
  })

  it('copies the link and the code', () => {
    jest.useFakeTimers()
    jest.spyOn(service, 'createPairingCode').mockReturnValue(of(code()))
    jest.spyOn(service, 'getPairingCode').mockReturnValue(of(code()))
    const copy = jest
      .spyOn(TestBed.inject(Clipboard), 'copy')
      .mockReturnValue(true)
    create()
    fixture.debugElement.query(By.css('.copy-link')).nativeElement.click()
    expect(copy).toHaveBeenCalledWith('https://paperless.test/#pair=ABCD-EFGH')
    expect(component.copied()).toBe('link')
    fixture.debugElement.query(By.css('.copy-code')).nativeElement.click()
    expect(copy).toHaveBeenCalledWith('ABCD-EFGH')
    expect(component.copied()).toBe('code')
    jest.advanceTimersByTime(3000)
    expect(component.copied()).toBeNull()
    component.close()
  })

  it('closes the modal and stops polling', () => {
    jest.useFakeTimers()
    jest.spyOn(service, 'createPairingCode').mockReturnValue(of(code()))
    jest.spyOn(service, 'getPairingCode').mockReturnValue(of(code()))
    const close = jest.spyOn(activeModal, 'close')
    create()
    fixture.debugElement.query(By.css('.close-dialog')).nativeElement.click()
    expect(close).toHaveBeenCalled()
    jest.advanceTimersByTime(PAIRING_POLL_MS * 2)
    expect(service.getPairingCode).not.toHaveBeenCalled()
  })
})
