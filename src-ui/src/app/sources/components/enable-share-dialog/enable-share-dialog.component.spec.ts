import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { SourceDrive } from '../../data/sources'
import { AgentDevice, AgentShare } from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { EnableShareDialogComponent } from './enable-share-dialog.component'

const share = {
  id: 20,
  device: 1,
  share_id: 's-1',
  name: 'Documents',
  native_root: 'D:\\Documents',
  state: 'pending',
  present: true,
  drive: null,
} as AgentShare

const device = { id: 1, account: 5, name: 'Office PC' } as AgentDevice

const drive: SourceDrive = {
  id: 31,
  account: 5,
  kind: 'other',
  external_id: 's-1',
  root_path: '/',
  name: 'Documents (Office PC)',
}

describe('EnableShareDialogComponent', () => {
  let fixture: ComponentFixture<EnableShareDialogComponent>
  let component: EnableShareDialogComponent
  let sourcesService: SourcesService
  let agentService: WindowsAgentService
  let activeModal: NgbActiveModal

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [EnableShareDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    sourcesService = TestBed.inject(SourcesService)
    agentService = TestBed.inject(WindowsAgentService)
    activeModal = TestBed.inject(NgbActiveModal)
    jest
      .spyOn(sourcesService, 'defaultRules')
      .mockReturnValue(
        of([{ kind: 'include', expression: '*.pdf', comment: '' }])
      )
    jest
      .spyOn(sourcesService, 'preview')
      .mockReturnValue(
        throwError(() => ({ error: { code: 'preview_not_supported' } }))
      )
    fixture = TestBed.createComponent(EnableShareDialogComponent)
    component = fixture.componentInstance
    component.device.set(device)
    component.share.set(share)
    fixture.detectChanges()
  })

  it('starts with the default rules and the share as target', () => {
    expect(component.rules()).toEqual([
      { kind: 'include', expression: '*.pdf', comment: '' },
    ])
    expect(component.target()).toEqual({
      account: 5,
      kind: 'other',
      external_id: 's-1',
      root_path: '/',
    })
    expect(component.defaultName()).toBe('Documents (Office PC)')
    const text = fixture.nativeElement.textContent
    expect(text).toContain('D:\\Documents')
    expect(text).toContain('Office PC')
  })

  it('has no target without share', () => {
    component.share.set(null)
    expect(component.target()).toBeNull()
    expect(component.defaultName()).toBe('')
    component.save()
  })

  it('enables the share with name and rules', () => {
    const enable = jest
      .spyOn(agentService, 'enableShare')
      .mockReturnValue(of(drive))
    const close = jest.spyOn(activeModal, 'close')
    component.name.set('  Docs ')
    component.rules.set([
      {
        kind: 'include',
        expression: ' D:\\Documents\\Bills\\** ',
        comment: '',
      },
      { kind: 'exclude', expression: '', comment: '' },
      { kind: 'exclude', expression: '*.tmp', comment: '' },
    ])
    fixture.debugElement.query(By.css('.save-enable')).nativeElement.click()
    expect(enable).toHaveBeenCalledWith(20, {
      name: 'Docs',
      rules: [
        {
          kind: 'include',
          expression: 'D:\\Documents\\Bills\\**',
          comment: '',
        },
        { kind: 'exclude', expression: '*.tmp', comment: '' },
      ],
    })
    expect(close).toHaveBeenCalledWith(drive)
  })

  it('leaves the name to the server when empty', () => {
    const enable = jest
      .spyOn(agentService, 'enableShare')
      .mockReturnValue(of(drive))
    component.save()
    expect(enable.mock.calls[0][1]).not.toHaveProperty('name')
  })

  it('maps rule errors to the rows that were sent', () => {
    jest.spyOn(agentService, 'enableShare').mockReturnValue(
      throwError(() => ({
        error: { rules: [{}, { expression: ['outside the shared folder'] }] },
      }))
    )
    component.rules.set([
      { kind: 'include', expression: '*.pdf', comment: '' },
      { kind: 'include', expression: '', comment: '' },
      { kind: 'include', expression: 'E:\\Other\\**', comment: '' },
    ])
    component.save()
    expect(component.ruleErrors()).toEqual([
      {},
      {},
      { expression: ['outside the shared folder'] },
    ])
    expect(component.error()).toContain('invalid')
    expect(component.saving()).toBe(false)
  })

  it('explains other errors', () => {
    const enable = jest.spyOn(agentService, 'enableShare')
    for (const [body, text] of [
      [{ code: 'share_missing' }, 'no longer shares'],
      [{ code: 'revoked' }, 'revoked'],
      [{ name: ['A source with this name already exists.'] }, 'name'],
      [{ short_name: ['in use'] }, 'in use'],
      [{ detail: 'Boom' }, 'Boom'],
      [{}, 'could not be enabled'],
    ] as const) {
      enable.mockReturnValueOnce(throwError(() => ({ error: body })))
      component.save()
      expect(component.error()).toContain(text)
    }
  })
})
