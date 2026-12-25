import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { FormControl, FormGroup } from '@angular/forms'
import { By } from '@angular/platform-browser'
import { of } from 'rxjs'
import { TagsComponent } from 'src/app/components/common/input/tags/tags.component'
import {
  WorkflowTrigger,
  WorkflowTriggerType,
} from 'src/app/data/workflow-trigger'
import { TagService } from 'src/app/services/rest/tag.service'
import { supportsSourceFilter } from '../../data/workflow-source-filter'
import {
  TAG_TRIGGER_TYPES,
  withoutUnsupportedTriggerTags,
} from '../../data/workflow-tag-trigger'
import { WorkflowTriggerTagsComponent } from './workflow-trigger-tags.component'

describe('WorkflowTriggerTagsComponent', () => {
  let fixture: ComponentFixture<WorkflowTriggerTagsComponent>
  let form: FormGroup

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const tags = () => query('pngx-input-tags')?.componentInstance

  function create(trigger: Partial<WorkflowTrigger>) {
    form = new FormGroup({
      id: new FormControl(trigger.id ?? null),
      type: new FormControl(trigger.type),
      trigger_tags: new FormControl(trigger.trigger_tags ?? []),
    })
    fixture = TestBed.createComponent(WorkflowTriggerTagsComponent)
    fixture.componentRef.setInput('trigger', form)
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [WorkflowTriggerTagsComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    jest.spyOn(TestBed.inject(TagService), 'listAll').mockReturnValue(
      of({
        count: 2,
        all: [1, 2],
        results: [
          { id: 1, name: 'Paid' },
          { id: 2, name: 'Open' },
        ],
      }) as any
    )
  })

  it('writes the selected tags into the trigger', () => {
    create({ type: WorkflowTriggerType.TagAssigned })
    const input = tags() as TagsComponent
    input.value = [2]
    input.onChange([2])
    expect(form.value.trigger_tags).toEqual([2])
  })

  it('is only shown for tag triggers and explains the type', () => {
    create({ type: WorkflowTriggerType.DocumentUpdated })
    expect(tags()).toBeUndefined()
    form.get('type').setValue(WorkflowTriggerType.TagAssigned)
    fixture.detectChanges()
    expect(tags()).toBeDefined()
    expect(query('p').nativeElement.textContent).toContain('is assigned to')
    form.get('type').setValue(WorkflowTriggerType.TagRemoved)
    fixture.detectChanges()
    expect(query('p').nativeElement.textContent).toContain('is removed from')
  })

  it('warns when the tags of a stored trigger were deleted', () => {
    create({ type: WorkflowTriggerType.TagRemoved })
    expect(query('.trigger-tags-deleted')).toBeNull()
    create({ id: 5, type: WorkflowTriggerType.TagRemoved })
    expect(query('.trigger-tags-deleted')).not.toBeNull()
    form.get('trigger_tags').setValue([1])
    fixture.detectChanges()
    expect(query('.trigger-tags-deleted')).toBeNull()
  })

  it('shows the error of the API', () => {
    create({ type: WorkflowTriggerType.TagAssigned })
    fixture.componentRef.setInput('errors', {
      trigger_tags: ['Select at least one tag.'],
    })
    fixture.detectChanges()
    expect(query('.trigger-tags-error').nativeElement.textContent).toBe(
      'Select at least one tag.'
    )
  })

  it('clears the tags of other trigger types only', () => {
    const trigger = { type: WorkflowTriggerType.Manual, trigger_tags: [1] }
    withoutUnsupportedTriggerTags(trigger)
    expect(trigger.trigger_tags).toEqual([])
    const tagTrigger = {
      type: WorkflowTriggerType.TagRemoved,
      trigger_tags: [1],
    }
    withoutUnsupportedTriggerTags(tagTrigger)
    expect(tagTrigger.trigger_tags).toEqual([1])
  })

  it('has the filters for sources, too', () => {
    expect(TAG_TRIGGER_TYPES.every(supportsSourceFilter)).toBe(true)
  })
})
