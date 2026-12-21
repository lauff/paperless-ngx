import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { of, throwError } from 'rxjs'
import { RulePreview } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  PREVIEW_DEBOUNCE_MS,
  PREVIEW_MAX_RETRY_S,
  RulePreviewComponent,
  remapPreview,
} from './rule-preview.component'

const result: RulePreview = {
  total: 5,
  included: 2,
  excluded: 3,
  not_included: 1,
  truncated: false,
  limit: 50000,
  included_samples: ['/a.pdf', '/b.pdf'],
  excluded_samples: [
    { path: '/Pictures/x.jpg', rule: 1 },
    { path: '/c.txt', rule: null },
  ],
  rule_counts: [2, 2],
}

describe('remapPreview', () => {
  it('maps API rule indexes back to editor indexes', () => {
    const mapped = remapPreview(result, [0, 2], 3)
    expect(mapped.rule_counts).toEqual([2, 0, 2])
    expect(mapped.excluded_samples[0].rule).toBe(2)
    expect(mapped.excluded_samples[1].rule).toBeNull()
  })
})

describe('RulePreviewComponent', () => {
  let fixture: ComponentFixture<RulePreviewComponent>
  let component: RulePreviewComponent
  let service: SourcesService
  let previewSpy: jest.SpyInstance

  afterEach(() => jest.useRealTimers())

  beforeEach(() => {
    jest.useFakeTimers()
    TestBed.configureTestingModule({
      imports: [RulePreviewComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    previewSpy = jest.spyOn(service, 'preview').mockReturnValue(of(result))
    fixture = TestBed.createComponent(RulePreviewComponent)
    component = fixture.componentInstance
  })

  function render(target, rules) {
    fixture.componentRef.setInput('target', target)
    fixture.componentRef.setInput('rules', rules)
    fixture.detectChanges()
  }

  it('asks to choose a folder without target', () => {
    render(null, [])
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(previewSpy).not.toHaveBeenCalled()
    expect(fixture.nativeElement.textContent).toContain('Choose a folder')
  })

  it('debounces, skips empty rows and remaps the result', () => {
    const emitted = []
    component.previewChange.subscribe((p) => emitted.push(p))
    const errors = []
    component.errorsChange.subscribe((e) => errors.push(e))
    render({ id: 4 }, [
      { kind: 'include', expression: '*.pdf' },
      { kind: 'include', expression: '  ' },
      { kind: 'exclude', expression: 'Pictures/' },
    ])
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS - 1)
    expect(previewSpy).not.toHaveBeenCalled()
    jest.advanceTimersByTime(1)
    fixture.detectChanges()
    expect(previewSpy).toHaveBeenCalledWith({ id: 4 }, [
      { kind: 'include', expression: '*.pdf' },
      { kind: 'exclude', expression: 'Pictures/' },
    ])
    expect(component.preview().rule_counts).toEqual([2, 0, 2])
    expect(emitted).toHaveLength(1)
    expect(errors).toEqual([[]])
    const text = fixture.nativeElement.textContent
    expect(text).toContain('/a.pdf')
    expect(
      fixture.debugElement.query(By.css('.preview-included')).nativeElement
        .textContent
    ).toContain('2')
    // skipped files on demand, labelled with the deciding rule
    fixture.debugElement.query(By.css('.toggle-excluded')).nativeElement.click()
    fixture.detectChanges()
    const excluded = fixture.debugElement.query(
      By.css('.preview-excluded-samples')
    ).nativeElement.textContent
    expect(excluded).toContain('Pictures/')
    expect(excluded).toContain('no include rule')
  })

  it('previews stored rules when rules is null', () => {
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    expect(previewSpy).toHaveBeenCalledWith({ id: 4 }, null)
    expect(component.preview()).toEqual(result)
  })

  it('shows truncation', () => {
    previewSpy.mockReturnValue(of({ ...result, truncated: true, limit: 10 }))
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.preview-truncated'))
    ).not.toBeNull()
  })

  it('shows that the first sync is still running', () => {
    previewSpy.mockReturnValue(of({ ...result, partial: true }))
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(
      fixture.debugElement.query(By.css('.preview-partial')).nativeElement
        .textContent
    ).toContain('first sync is still running')
  })

  it('retries automatically after the source throttled', () => {
    previewSpy.mockReturnValueOnce(
      throwError(() => ({ error: { code: 'throttled', retry_after: '42' } }))
    )
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(component.error()).toContain('42 seconds')
    expect(previewSpy).toHaveBeenCalledTimes(1)
    jest.advanceTimersByTime(42000 + PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(previewSpy).toHaveBeenCalledTimes(2)
    expect(component.error()).toBeNull()
    expect(component.preview()).toEqual(result)
  })

  it('caps the retry delay and drops it when the rules change', () => {
    previewSpy.mockReturnValueOnce(
      throwError(() => ({ error: { code: 'throttled', retry_after: '9999' } }))
    )
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    expect(component.error()).toContain(`${PREVIEW_MAX_RETRY_S} seconds`)
    fixture.componentRef.setInput('rules', [
      { kind: 'include', expression: '*.pdf' },
    ])
    fixture.detectChanges()
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    expect(previewSpy).toHaveBeenCalledTimes(2)
    jest.advanceTimersByTime(PREVIEW_MAX_RETRY_S * 1000 + PREVIEW_DEBOUNCE_MS)
    expect(previewSpy).toHaveBeenCalledTimes(2)
  })

  it('stops a pending retry when destroyed', () => {
    previewSpy.mockReturnValueOnce(
      throwError(() => ({ error: { code: 'throttled' } }))
    )
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    expect(component.error()).toContain('60 seconds')
    fixture.destroy()
    jest.advanceTimersByTime(120000)
    expect(previewSpy).toHaveBeenCalledTimes(1)
  })

  it('maps rule errors to editor indexes', () => {
    previewSpy.mockReturnValue(
      throwError(() => ({ error: { rules: [{}, { expression: ['bad'] }] } }))
    )
    const errors = []
    component.errorsChange.subscribe((e) => errors.push(e))
    render({ id: 4 }, [
      { kind: 'include', expression: '*.pdf' },
      { kind: 'include', expression: '' },
      { kind: 'exclude', expression: '[x' },
    ])
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(errors[0]).toEqual([{}, {}, { expression: ['bad'] }])
    expect(component.preview()).toBeNull()
    expect(
      fixture.debugElement.query(By.css('.preview-error')).nativeElement
        .textContent
    ).toContain('Fix the invalid rules')
  })

  it.each([
    [{ code: 'preview_not_supported' }, 'cannot show a preview'],
    [{ code: 'reauth_required' }, 'signed in again'],
    [{ detail: 'Folder is gone' }, 'Folder is gone'],
    [{}, 'could not be loaded'],
  ])('shows API error %p', (body, text) => {
    previewSpy.mockReturnValue(throwError(() => ({ error: body })))
    render({ id: 4 }, null)
    jest.advanceTimersByTime(PREVIEW_DEBOUNCE_MS)
    fixture.detectChanges()
    expect(component.error()).toContain(text)
  })

  it('falls back to a rule number for unknown indexes', () => {
    fixture.componentRef.setInput('rules', [])
    expect(component.ruleLabel(3)).toBe('#4')
  })
})
