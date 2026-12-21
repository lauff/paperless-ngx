import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { of } from 'rxjs'
import { RuleSpec } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { RulesEditorComponent } from './rules-editor.component'

const rules: RuleSpec[] = [
  { kind: 'include', expression: '*.pdf', comment: 'PDF' },
  { kind: 'exclude', expression: 'Pictures/', comment: '' },
  { kind: 'include', expression: '*.jpg', comment: '' },
]

describe('RulesEditorComponent', () => {
  let fixture: ComponentFixture<RulesEditorComponent>
  let component: RulesEditorComponent

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [RulesEditorComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    fixture = TestBed.createComponent(RulesEditorComponent)
    component = fixture.componentInstance
    component.rules.set(rules)
    fixture.detectChanges()
  })

  function rows(kind: string) {
    return fixture.debugElement.queryAll(
      By.css(`[data-kind="${kind}"] .rule-row`)
    )
  }

  it('shows includes and excludes separately with stable indexes', () => {
    expect(component.includes().map((r) => r.index)).toEqual([0, 2])
    expect(component.excludes().map((r) => r.index)).toEqual([1])
    expect(rows('include')).toHaveLength(2)
    expect(rows('exclude')).toHaveLength(1)
  })

  it('adds, updates and removes rules', () => {
    component.add('exclude')
    expect(component.rules()[3]).toEqual({
      kind: 'exclude',
      expression: '',
      comment: '',
    })
    component.update(3, { expression: 'Videos/' })
    expect(component.rules()[3].expression).toBe('Videos/')
    expect(rules[1].expression).toBe('Pictures/') // input not mutated
    component.remove(0)
    expect(component.rules().map((r) => r.expression)).toEqual([
      'Pictures/',
      '*.jpg',
      'Videos/',
    ])
  })

  it('edits through the inputs and buttons', () => {
    const input: HTMLInputElement = rows('exclude')[0].query(
      By.css('.rule-expression')
    ).nativeElement
    input.value = 'Bilder/'
    input.dispatchEvent(new Event('input'))
    expect(component.rules()[1].expression).toBe('Bilder/')
    rows('include')[1].query(By.css('.rule-remove')).nativeElement.click()
    expect(component.rules()).toHaveLength(2)
    fixture.debugElement
      .query(By.css('[data-kind="include"] button.btn-outline-primary'))
      .nativeElement.click()
    expect(component.rules()[2].kind).toBe('include')
  })

  it('shows errors and counts by index', () => {
    fixture.componentRef.setInput('errors', [{}, { expression: ['bad'] }])
    fixture.componentRef.setInput('ruleCounts', [5, 3, 0])
    fixture.detectChanges()
    const exclude = rows('exclude')[0]
    expect(
      exclude.query(By.css('.invalid-feedback')).nativeElement.textContent
    ).toContain('bad')
    expect(
      exclude.query(By.css('.rule-count')).nativeElement.textContent.trim()
    ).toBe('3')
    expect(component.errorFor(0)).toBeNull()
    expect(component.countFor(7)).toBeNull()
    fixture.componentRef.setInput('errors', [{ kind: ['unknown'] }])
    expect(component.errorFor(0)).toBe('unknown')
  })

  it('shows placeholders without rules', () => {
    component.clear()
    fixture.detectChanges()
    expect(component.rules()).toEqual([])
    expect(fixture.nativeElement.textContent).toContain('No include rules')
    expect(fixture.nativeElement.textContent).toContain('No exclude rules')
  })

  it('loads the default rules', () => {
    const service = TestBed.inject(SourcesService)
    jest
      .spyOn(service, 'defaultRules')
      .mockReturnValue(of([{ kind: 'include', expression: '*.txt' }]))
    fixture.debugElement.query(By.css('.load-defaults')).nativeElement.click()
    expect(component.rules()).toEqual([
      { kind: 'include', expression: '*.txt' },
    ])
  })

  it('can be disabled', () => {
    fixture.componentRef.setInput('disabled', true)
    fixture.detectChanges()
    const buttons = fixture.debugElement.queryAll(By.css('button'))
    expect(buttons.every((b) => b.nativeElement.disabled)).toBe(true)
  })
})
