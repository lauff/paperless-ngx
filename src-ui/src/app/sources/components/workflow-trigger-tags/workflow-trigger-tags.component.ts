import {
  Component,
  DestroyRef,
  OnInit,
  computed,
  inject,
  input,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import { FormGroup, ReactiveFormsModule } from '@angular/forms'
import { TagsComponent } from 'src/app/components/common/input/tags/tags.component'
import { WorkflowTriggerType } from 'src/app/data/workflow-trigger'
import { isTagTrigger } from '../../data/workflow-tag-trigger'

/**
 * Tags of the workflow triggers "Tag Assigned" and "Tag Removed" (#207), part
 * of upstream's workflow dialog. Works on the control `trigger_tags` of the
 * trigger's form group. Hidden for all other trigger types.
 */
@Component({
  selector: 'pngx-sources-workflow-trigger-tags',
  templateUrl: './workflow-trigger-tags.component.html',
  imports: [ReactiveFormsModule, TagsComponent],
})
export class WorkflowTriggerTagsComponent implements OnInit {
  private readonly destroyRef = inject(DestroyRef)

  readonly trigger = input.required<FormGroup>()
  /** Error response for this trigger */
  readonly errors = input<Record<string, unknown> | null>(null)

  private readonly type = signal<WorkflowTriggerType | null>(null)
  private readonly empty = signal(false)

  readonly visible = computed(() => isTagTrigger(this.type()))
  readonly removes = computed(
    () => this.type() === WorkflowTriggerType.TagRemoved
  )
  /** A stored trigger always had tags, so they were deleted. */
  readonly deleted = computed(() => this.empty() && !!this.trigger().value.id)

  readonly error = computed(() => {
    const error = this.errors()?.['trigger_tags']
    return Array.isArray(error) ? error.join(' ') : (error as string)
  })

  ngOnInit() {
    this.update()
    for (const name of ['type', 'trigger_tags']) {
      this.trigger()
        .get(name)
        .valueChanges.pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe(() => this.update())
    }
  }

  private update() {
    this.type.set(this.trigger().get('type').value)
    this.empty.set(!this.trigger().get('trigger_tags').value?.length)
  }
}
