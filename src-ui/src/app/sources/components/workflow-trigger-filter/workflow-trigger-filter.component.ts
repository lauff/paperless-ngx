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
import { SelectComponent } from 'src/app/components/common/input/select/select.component'
import { TextComponent } from 'src/app/components/common/input/text/text.component'
import { WorkflowTriggerType } from 'src/app/data/workflow-trigger'
import { DriveFilterOption } from '../../data/source-filter'
import { supportsSourceFilter } from '../../data/workflow-source-filter'
import { SourcesService } from '../../services/sources.service'

/**
 * Source and source path of a workflow trigger (#206), part of upstream's
 * workflow dialog. Works on the controls `filter_source_drives` and
 * `filter_source_path` of the trigger's form group. Hidden while there are no
 * sources, unless the trigger already has such a filter.
 *
 * `filter_source_drives` is `null` for any source. An empty list comes from the
 * server when the selected sources were removed: the trigger then matches
 * nothing, and stays that way until the user decides.
 */
@Component({
  selector: 'pngx-sources-workflow-trigger-filter',
  templateUrl: './workflow-trigger-filter.component.html',
  imports: [ReactiveFormsModule, SelectComponent, TextComponent],
})
export class WorkflowTriggerFilterComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly destroyRef = inject(DestroyRef)

  readonly trigger = input.required<FormGroup>()
  /** Error response for this trigger */
  readonly errors = input<Record<string, unknown> | null>(null)

  private readonly drives = signal<DriveFilterOption[]>([])
  private readonly type = signal<WorkflowTriggerType | null>(null)
  private readonly selected = signal<number[] | null>(null)
  private readonly path = signal<string | null>(null)

  readonly removed = computed(() => this.selected()?.length === 0)

  readonly visible = computed(
    () =>
      supportsSourceFilter(this.type()) &&
      (this.drives().length > 0 || this.selected() !== null || !!this.path())
  )

  /** The drives, plus selected ones that this user may not see. */
  readonly options = computed(() => {
    const known = this.drives().map(({ id, name }) => ({ id, name }))
    const unknown = (this.selected() ?? [])
      .filter((id) => !known.some((drive) => drive.id === id))
      .map((id) => ({
        id,
        name: $localize`:@@sources.workflow.unknown:Source ${id}:ID:`,
      }))
    return [...known, ...unknown]
  })

  ngOnInit() {
    this.sourcesService.filterOptions().subscribe({
      next: (drives) => this.drives.set(drives),
      // No permission: only an existing filter is shown
      error: () => {},
    })
    this.update()
    const { type, filter_source_drives, filter_source_path } =
      this.trigger().controls
    filter_source_drives.valueChanges
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((value) => {
        // The user removed the last source from the field
        if (value?.length === 0) this.allowAll()
        else this.update()
      })
    for (const control of [type, filter_source_path]) {
      control.valueChanges
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe(() => this.update())
    }
  }

  allowAll() {
    this.trigger().get('filter_source_drives').setValue(null)
  }

  error(field: string): string | undefined {
    const error = this.errors()?.[field]
    return Array.isArray(error) ? error.join(' ') : (error as string)
  }

  private update() {
    const value = (name: string) => this.trigger().get(name).value ?? null
    this.type.set(value('type'))
    this.selected.set(value('filter_source_drives'))
    this.path.set(value('filter_source_path'))
  }
}
