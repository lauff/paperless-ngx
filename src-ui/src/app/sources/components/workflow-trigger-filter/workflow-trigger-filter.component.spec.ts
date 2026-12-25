import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { FormControl, FormGroup } from '@angular/forms'
import { By } from '@angular/platform-browser'
import { of, throwError } from 'rxjs'
import { SelectComponent } from 'src/app/components/common/input/select/select.component'
import {
  WorkflowTrigger,
  WorkflowTriggerType,
} from 'src/app/data/workflow-trigger'
import { DriveFilterOption } from '../../data/source-filter'
import { withoutUnsupportedSourceFilter } from '../../data/workflow-source-filter'
import { SourcesService } from '../../services/sources.service'
import { WorkflowTriggerFilterComponent } from './workflow-trigger-filter.component'

const DRIVES = [
  { id: 1, name: 'Business' },
  { id: 2, name: 'NAS' },
] as DriveFilterOption[]

describe('WorkflowTriggerFilterComponent', () => {
  let fixture: ComponentFixture<WorkflowTriggerFilterComponent>
  let form: FormGroup
  let service: SourcesService

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const select = () =>
    query('.source-drives').componentInstance as SelectComponent
  const pathInput = () =>
    query('.source-path input').nativeElement as HTMLInputElement

  function create(
    trigger: Partial<WorkflowTrigger> = {},
    drives: DriveFilterOption[] | null = DRIVES
  ) {
    jest
      .spyOn(service, 'filterOptions')
      .mockReturnValue(drives ? of(drives) : throwError(() => new Error('403')))
    form = new FormGroup({
      type: new FormControl(trigger.type ?? WorkflowTriggerType.DocumentAdded),
      filter_source_drives: new FormControl(
        trigger.filter_source_drives ?? null
      ),
      filter_source_path: new FormControl(trigger.filter_source_path ?? null),
    })
    fixture = TestBed.createComponent(WorkflowTriggerFilterComponent)
    fixture.componentRef.setInput('trigger', form)
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [WorkflowTriggerFilterComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
  })

  it('writes the selected sources and the path into the trigger', () => {
    create()
    expect(select().items.map((item) => item.name)).toEqual(['Business', 'NAS'])
    select().value = [2]
    select().onChange([2])
    pathInput().value = '/Taxes/'
    pathInput().dispatchEvent(new Event('input'))
    expect(form.value.filter_source_drives).toEqual([2])
    expect(form.value.filter_source_path).toEqual('/Taxes/')
  })

  it('means any source when the last one is taken out of the field', () => {
    create({ filter_source_drives: [2] })
    select().onChange([])
    fixture.detectChanges()
    expect(form.value.filter_source_drives).toBeNull()
    expect(query('.source-removed')).toBeNull()
  })

  it('keeps matching nothing after the sources were removed', () => {
    create({ filter_source_drives: [] })
    expect(form.value.filter_source_drives).toEqual([])
    query('.source-removed button').nativeElement.click()
    fixture.detectChanges()
    expect(form.value.filter_source_drives).toBeNull()
    expect(query('.source-removed')).toBeNull()
  })

  it('accepts another source after the sources were removed', () => {
    create({ filter_source_drives: [] })
    select().onChange([1])
    fixture.detectChanges()
    expect(form.value.filter_source_drives).toEqual([1])
    expect(query('.source-removed')).toBeNull()
  })

  it.each([
    [WorkflowTriggerType.Consumption, true],
    [WorkflowTriggerType.DocumentAdded, true],
    [WorkflowTriggerType.DocumentUpdated, true],
    [WorkflowTriggerType.Scheduled, false],
    [WorkflowTriggerType.Manual, false],
  ])('is offered for trigger type %s: %s', (type, offered) => {
    create()
    form.get('type').setValue(type)
    fixture.detectChanges()
    expect(query('.source-drives') !== null).toBe(offered)

    const trigger = { ...form.value, filter_source_path: 'x' }
    withoutUnsupportedSourceFilter(trigger)
    expect(trigger.filter_source_path).toBe(offered ? 'x' : null)
  })

  it('is hidden without sources', () => {
    create({}, [])
    expect(query('.source-drives')).toBeNull()
  })

  it('still shows an existing filter to users who may not see its source', () => {
    create({ filter_source_drives: [7] }, null)
    expect(select().items).toEqual([
      expect.objectContaining({ id: 7, name: 'Source 7' }),
    ])
    expect(form.value.filter_source_drives).toEqual([7])
  })

  it('shows errors of the server', () => {
    create()
    fixture.componentRef.setInput('errors', {
      filter_source_path: ['Invalid path pattern.'],
    })
    fixture.detectChanges()
    expect(query('.source-path').nativeElement.textContent).toContain(
      'Invalid path pattern.'
    )
  })
})
