import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { of, throwError } from 'rxjs'
import { SourcesService } from '../../services/sources.service'
import { PathTestComponent } from './path-test.component'

describe('PathTestComponent', () => {
  let fixture: ComponentFixture<PathTestComponent>
  let component: PathTestComponent
  let testSpy: jest.SpyInstance

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [PathTestComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    testSpy = jest.spyOn(TestBed.inject(SourcesService), 'testPath')
    fixture = TestBed.createComponent(PathTestComponent)
    component = fixture.componentInstance
  })

  it('does nothing without target or path', () => {
    fixture.detectChanges()
    component.test()
    fixture.componentRef.setInput('target', { id: 1 })
    component.path.set('   ')
    component.test()
    expect(testSpy).not.toHaveBeenCalled()
  })

  it('reports the deciding rule as typed in the editor', () => {
    testSpy.mockReturnValue(
      of({
        path: '/Pictures/IMG_1234.jpg',
        included: false,
        rule: 1,
        kind: 'exclude',
        expression: '/Pictures/',
      })
    )
    fixture.componentRef.setInput('target', { id: 1 })
    fixture.componentRef.setInput('rules', [
      { kind: 'include', expression: '*.jpg' },
      { kind: 'include', expression: '' },
      { kind: 'exclude', expression: '/mnt/docs/Pictures/' },
    ])
    fixture.detectChanges()
    const input: HTMLInputElement = fixture.debugElement.query(
      By.css('input')
    ).nativeElement
    input.value = '/Pictures/IMG_1234.jpg'
    input.dispatchEvent(new Event('input'))
    fixture.detectChanges()
    fixture.debugElement.query(By.css('.test-button')).nativeElement.click()
    fixture.detectChanges()
    expect(testSpy).toHaveBeenCalledWith({ id: 1 }, '/Pictures/IMG_1234.jpg', [
      { kind: 'include', expression: '*.jpg' },
      { kind: 'exclude', expression: '/mnt/docs/Pictures/' },
    ])
    expect(component.ruleExpression()).toBe('/mnt/docs/Pictures/')
    const text = fixture.debugElement.query(By.css('.test-result'))
      .nativeElement.textContent
    expect(text).toContain('would be skipped')
    expect(text).toContain('/mnt/docs/Pictures/')
  })

  it('uses stored rules and their normalized form', () => {
    testSpy.mockReturnValue(
      of({
        path: '/a.pdf',
        included: true,
        rule: 0,
        kind: 'include',
        expression: '*.pdf',
      })
    )
    fixture.componentRef.setInput('target', { id: 1 })
    component.path.set('/a.pdf')
    component.test()
    fixture.detectChanges()
    expect(testSpy).toHaveBeenCalledWith({ id: 1 }, '/a.pdf', null)
    expect(component.ruleExpression()).toBe('*.pdf')
    expect(fixture.nativeElement.textContent).toContain('would be indexed')
  })

  it('explains when no include rule matched', () => {
    testSpy.mockReturnValue(
      of({
        path: '/a.txt',
        included: false,
        rule: null,
        kind: null,
        expression: null,
      })
    )
    fixture.componentRef.setInput('target', { id: 1 })
    component.path.set('/a.txt')
    component.test()
    fixture.detectChanges()
    expect(fixture.nativeElement.textContent).toContain(
      'No include rule matches'
    )
  })

  it.each([
    [{ path: ['Path leaves the source root'] }, 'leaves the source root'],
    [{ rules: [{}] }, 'invalid rules'],
    [{}, 'could not be tested'],
  ])('shows error %p', (body, text) => {
    testSpy.mockReturnValue(throwError(() => ({ error: body })))
    fixture.componentRef.setInput('target', { id: 1 })
    component.path.set('/x')
    component.test()
    expect(component.error()).toContain(text)
    expect(component.result()).toBeNull()
  })
})
