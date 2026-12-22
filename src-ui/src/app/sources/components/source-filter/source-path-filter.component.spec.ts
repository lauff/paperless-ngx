import { ComponentFixture, TestBed } from '@angular/core/testing'
import { FILTER_SOURCE_PATH } from '../../data/source-filter'
import { SourceFilterSelectionModel } from './source-filter-selection-model'
import { SourcePathFilterComponent } from './source-path-filter.component'

describe('SourcePathFilterComponent', () => {
  let fixture: ComponentFixture<SourcePathFilterComponent>
  let component: SourcePathFilterComponent
  let emitted: jest.Mock

  beforeEach(() => {
    jest.useFakeTimers()
    TestBed.configureTestingModule({ imports: [SourcePathFilterComponent] })
    fixture = TestBed.createComponent(SourcePathFilterComponent)
    component = fixture.componentInstance
    component.selectionModel = new SourceFilterSelectionModel()
    emitted = jest.fn()
    component.pathChange.subscribe(emitted)
    fixture.detectChanges()
  })

  afterEach(() => jest.useRealTimers())

  function type(text: string) {
    const input: HTMLInputElement = fixture.nativeElement.querySelector('input')
    input.value = text
    input.dispatchEvent(new Event('input'))
  }

  it('filters after a typing pause', () => {
    type('Steu')
    jest.advanceTimersByTime(300)
    type('Steuern ')
    jest.advanceTimersByTime(300)
    expect(emitted).not.toHaveBeenCalled()
    jest.advanceTimersByTime(100)
    expect(emitted).toHaveBeenCalledTimes(1)
    expect(component.selectionModel.toRules()).toEqual([
      { rule_type: FILTER_SOURCE_PATH, value: 'Steuern' },
    ])
    expect(component.active).toBe(true)
  })

  it('filters at once on Enter', () => {
    type('/nas/**/mz23/')
    fixture.nativeElement
      .querySelector('input')
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
    expect(emitted).toHaveBeenCalledTimes(1)
    jest.advanceTimersByTime(1000)
    expect(emitted).toHaveBeenCalledTimes(1)
  })

  it('clears the path with the badge', () => {
    component.selectionModel.applyRules([
      { rule_type: FILTER_SOURCE_PATH, value: 'Steuern' },
    ])
    fixture.changeDetectorRef.markForCheck()
    fixture.detectChanges()
    fixture.nativeElement.querySelector('pngx-clearable-badge button').click()
    expect(emitted).toHaveBeenCalledTimes(1)
    expect(component.active).toBe(false)
    expect(component.selectionModel.toRules()).toEqual([])
  })

  it('focuses the input when opened', () => {
    const focus = jest.spyOn(component.pathInput.nativeElement, 'focus')
    component.onOpenChange(false)
    jest.runAllTimers()
    expect(focus).not.toHaveBeenCalled()
    component.onOpenChange(true)
    jest.runAllTimers()
    expect(focus).toHaveBeenCalled()
  })

  it('does not filter after being destroyed', () => {
    type('x')
    fixture.destroy()
    jest.advanceTimersByTime(1000)
    expect(emitted).not.toHaveBeenCalled()
  })
})
