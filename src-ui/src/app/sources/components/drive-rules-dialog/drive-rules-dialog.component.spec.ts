import { DatePipe } from '@angular/common'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { IgnoredItem, PathRule } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { ToastService } from 'src/app/services/toast.service'
import {
  DriveRulesDialogComponent,
  IGNORED_PAGE_SIZE,
} from './drive-rules-dialog.component'

const storedRules: PathRule[] = [
  {
    id: 1,
    drive: 4,
    kind: 'include',
    expression: '*.pdf',
    normalized: '*.pdf',
    comment: 'PDF',
    position: 0,
  },
  {
    id: 2,
    drive: 4,
    kind: 'exclude',
    expression: '/mnt/x/Pictures/',
    normalized: '/Pictures/',
    comment: '',
    position: 1,
  },
]

function ignoredItem(id: number): IgnoredItem {
  return {
    id,
    drive: 4,
    drive_name: 'Main',
    external_id: `e${id}`,
    path: `/img${id}.jpg`,
    reason: id % 2 ? 'manual' : 'heuristic',
    created: '2026-12-20T10:00:00Z',
  }
}

describe('DriveRulesDialogComponent', () => {
  let fixture: ComponentFixture<DriveRulesDialogComponent>
  let component: DriveRulesDialogComponent
  let service: SourcesService
  let toast: ToastService

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [DriveRulesDialogComponent],
      providers: [
        DatePipe,
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    jest.spyOn(service, 'getRules').mockReturnValue(of(storedRules))
    jest.spyOn(service, 'preview').mockReturnValue(of(null))
    jest
      .spyOn(service, 'listIgnored')
      .mockReturnValue(
        of({ count: 1, next: null, previous: null, results: [ignoredItem(1)] })
      )
    fixture = TestBed.createComponent(DriveRulesDialogComponent)
    component = fixture.componentInstance
    component.drive.set({
      id: 4,
      account: 1,
      kind: 'local',
      external_id: '/mnt/x',
      root_path: '/',
      name: 'Main',
    })
    fixture.detectChanges()
  })

  it('loads the rules as typed and is not dirty', () => {
    expect(component.rules()).toEqual([
      { kind: 'include', expression: '*.pdf', comment: 'PDF' },
      { kind: 'exclude', expression: '/mnt/x/Pictures/', comment: '' },
    ])
    expect(component.loaded()).toBe(true)
    expect(component.dirty()).toBe(false)
    expect(component.target()).toEqual({ id: 4 })
    expect(
      fixture.debugElement.query(By.css('.save-rules')).nativeElement.disabled
    ).toBe(true)
    // an empty new row does not make it dirty
    component.rules.set([
      ...component.rules(),
      { kind: 'include', expression: '' },
    ])
    expect(component.dirty()).toBe(false)
  })

  it('saves all rules and closes', () => {
    const replace = jest.spyOn(service, 'replaceRules').mockReturnValue(of([]))
    const close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
    const info = jest.spyOn(toast, 'showInfo')
    component.rules.set([
      { kind: 'include', expression: ' *.pdf ', comment: 'PDF' },
      { kind: 'exclude', expression: '' },
      { kind: 'exclude', expression: 'Videos/' },
    ])
    expect(component.dirty()).toBe(true)
    fixture.detectChanges()
    fixture.debugElement.query(By.css('.save-rules')).nativeElement.click()
    expect(replace).toHaveBeenCalledWith(4, [
      { kind: 'include', expression: '*.pdf', comment: 'PDF' },
      { kind: 'exclude', expression: 'Videos/', comment: '' },
    ])
    expect(info).toHaveBeenCalledWith(expect.stringContaining('Main'))
    expect(close).toHaveBeenCalledWith(true)
    expect(component.dirty()).toBe(false)
  })

  it('maps rule errors to rows', () => {
    jest
      .spyOn(service, 'replaceRules')
      .mockReturnValue(
        throwError(() => ({ error: { rules: [{}, { expression: ['bad'] }] } }))
      )
    component.rules.set([
      { kind: 'include', expression: '*.pdf' },
      { kind: 'include', expression: '' },
      { kind: 'exclude', expression: '{x' },
    ])
    component.save()
    expect(component.ruleErrors()).toEqual([{}, {}, { expression: ['bad'] }])
    expect(component.error()).toContain('invalid')
    expect(component.saving()).toBe(false)
  })

  it('shows other save errors', () => {
    const spy = jest.spyOn(service, 'replaceRules')
    spy.mockReturnValue(throwError(() => ({ error: { detail: 'Nope' } })))
    component.save()
    expect(component.error()).toBe('Nope')
    spy.mockReturnValue(throwError(() => ({ error: {} })))
    component.save()
    expect(component.error()).toContain('could not be saved')
  })

  it('shows a load error', () => {
    ;(service.getRules as jest.Mock).mockReturnValue(throwError(() => ({})))
    fixture = TestBed.createComponent(DriveRulesDialogComponent)
    component = fixture.componentInstance
    component.drive.set({
      id: 4,
      account: 1,
      kind: 'local',
      external_id: '/x',
      root_path: '/',
      name: 'Main',
    })
    fixture.detectChanges()
    expect(component.error()).toContain('could not be loaded')
    expect(component.loaded()).toBe(false)
  })

  it('lists, pages and re-includes ignored files', () => {
    expect(service.listIgnored).toHaveBeenCalledWith(4, 1, IGNORED_PAGE_SIZE)
    expect(component.ignored()).toHaveLength(1)
    component.activeTab = 'ignored'
    fixture.detectChanges()
    expect(
      fixture.debugElement.queryAll(By.css('.ignored-list li'))
    ).toHaveLength(1)
    expect(fixture.nativeElement.textContent).toContain('/img1.jpg')

    ;(service.listIgnored as jest.Mock).mockReturnValue(
      of({ count: 120, next: null, previous: null, results: [ignoredItem(2)] })
    )
    component.loadIgnored(3)
    expect(component.ignoredPages).toBe(3)
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.ignored-next')).nativeElement.disabled
    ).toBe(true)

    const reinclude = jest
      .spyOn(service, 'reinclude')
      .mockReturnValue(of(undefined))
    const info = jest.spyOn(toast, 'showInfo')
    fixture.debugElement.query(By.css('.reinclude')).nativeElement.click()
    expect(reinclude).toHaveBeenCalledWith(2)
    expect(info).toHaveBeenCalledWith(expect.stringContaining('/img2.jpg'))
    // last item on page 3 removed: go back to page 2
    expect(service.listIgnored).toHaveBeenLastCalledWith(
      4,
      2,
      IGNORED_PAGE_SIZE
    )
  })

  it('reports re-include errors', () => {
    jest.spyOn(service, 'reinclude').mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    component.reinclude(ignoredItem(1))
    expect(error).toHaveBeenCalled()
  })

  it('shows the reason of each ignored file', () => {
    ;(service.listIgnored as jest.Mock).mockReturnValue(
      of({
        count: 3,
        next: null,
        previous: null,
        results: [
          ignoredItem(1),
          ignoredItem(2),
          { ...ignoredItem(3), reason: 'deleted' },
        ],
      })
    )
    component.loadIgnored(1)
    component.activeTab = 'ignored'
    fixture.detectChanges()
    const badges = fixture.debugElement
      .queryAll(By.css('.ignored-list .badge'))
      .map((b) => b.nativeElement.textContent.trim())
    expect(badges).toEqual(['manual', 'automatic', 'deleted'])
  })

  it('switches the photo heuristic on and off', () => {
    const update = jest
      .spyOn(service, 'updateDrive')
      .mockImplementation((id, changes) =>
        of({ ...component.drive(), ...changes } as any)
      )
    const info = jest.spyOn(toast, 'showInfo')
    component.activeTab = 'ignored'
    fixture.detectChanges()
    const toggle = fixture.debugElement.query(By.css('.photo-heuristic'))
    expect(toggle.nativeElement.checked).toBe(false)

    toggle.nativeElement.click()
    fixture.detectChanges()
    expect(update).toHaveBeenCalledWith(4, { photo_heuristic: true })
    expect(component.drive().photo_heuristic).toBe(true)
    expect(info).toHaveBeenLastCalledWith(
      expect.stringContaining('look like photos')
    )

    component.setPhotoHeuristic(false)
    expect(update).toHaveBeenLastCalledWith(4, { photo_heuristic: false })
    expect(component.drive().photo_heuristic).toBe(false)
    expect(info).toHaveBeenLastCalledWith(
      expect.stringContaining('without the photo check')
    )
    expect(component.savingPhotoHeuristic()).toBe(false)
  })

  it('reports photo heuristic errors and keeps the old value', () => {
    jest.spyOn(service, 'updateDrive').mockReturnValue(throwError(() => ({})))
    const error = jest.spyOn(toast, 'showError')
    component.setPhotoHeuristic(true)
    expect(error).toHaveBeenCalled()
    expect(component.drive().photo_heuristic).toBeFalsy()
    expect(component.savingPhotoHeuristic()).toBe(false)
  })

  it('ignores photo heuristic changes without a saved drive', () => {
    const update = jest.spyOn(service, 'updateDrive')
    component.drive.set(null)
    component.setPhotoHeuristic(true)
    expect(update).not.toHaveBeenCalled()
  })
})
