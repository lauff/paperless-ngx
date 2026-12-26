import {
  Component,
  DestroyRef,
  OnInit,
  computed,
  forwardRef,
  inject,
  input,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import {
  ControlValueAccessor,
  FormsModule,
  NG_VALUE_ACCESSOR,
} from '@angular/forms'
import { NgbDropdownModule } from '@ng-bootstrap/ng-bootstrap'
import { Observable, map } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import {
  CustomFieldQueriesModel,
  CustomFieldsQueryDropdownComponent,
} from 'src/app/components/common/custom-fields-query-dropdown/custom-fields-query-dropdown.component'
import { SelectComponent } from 'src/app/components/common/input/select/select.component'
import { TagsComponent } from 'src/app/components/common/input/tags/tags.component'
import { CorrespondentService } from 'src/app/services/rest/correspondent.service'
import { DocumentTypeService } from 'src/app/services/rest/document-type.service'
import { UserService } from 'src/app/services/rest/user.service'
import { CustomFieldQueryExpression } from 'src/app/utils/custom-field-query-element'
import {
  CONDITION_KINDS,
  Condition,
  ConditionKind,
  OBJECT_KINDS,
  StoragePathAssignment,
  StoragePathRuleChange,
  TAG_KINDS,
  TEXT_ALGORITHMS,
  TEXT_KINDS,
  inOrder,
  isIncomplete,
  newCondition,
  toConditions,
  toFilter,
  unreachable,
} from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'

interface Item {
  id: number
  name: string
}

interface Line extends Condition {
  /** Only for ``custom_fields`` */
  query?: CustomFieldQueriesModel
}

/**
 * When a storage path is assigned automatically (#214). Part of upstream's
 * storage path dialog, in place of the matching fields. Its value is the change
 * to save, ``{}`` as long as nothing changed. It stays ``null``, and the
 * component hidden, without access to the rules.
 */
@Component({
  selector: 'pngx-sources-storage-path-rule',
  templateUrl: './storage-path-rule.component.html',
  imports: [
    BootstrapIconComponent,
    CustomFieldsQueryDropdownComponent,
    FormsModule,
    NgbDropdownModule,
    SelectComponent,
    TagsComponent,
  ],
  providers: [
    {
      provide: NG_VALUE_ACCESSOR,
      useExisting: forwardRef(() => StoragePathRuleComponent),
      multi: true,
    },
  ],
})
export class StoragePathRuleComponent implements OnInit, ControlValueAccessor {
  private readonly sourcesService = inject(SourcesService)
  private readonly correspondentService = inject(CorrespondentService)
  private readonly documentTypeService = inject(DocumentTypeService)
  private readonly userService = inject(UserService)
  private readonly destroyRef = inject(DestroyRef)

  readonly storagePathId = input<number | undefined>(undefined)
  /** Error response of the dialog */
  readonly errors = input<Record<string, unknown> | null>(null)

  readonly loaded = signal(false)
  readonly disabled = signal(false)
  readonly enabled = signal(true)
  readonly assignment = signal<StoragePathAssignment>('learned')
  readonly conditions = signal<Line[]>([])
  /** Below a rule that matches every document */
  readonly unreachable = signal(false)
  readonly items = signal<Partial<Record<ConditionKind, Item[]>>>({})

  readonly algorithms = TEXT_ALGORITHMS
  readonly kindsLeft = computed(() => {
    const used = this.conditions().map(({ kind }) => kind)
    return CONDITION_KINDS.filter(({ id }) => !used.includes(id))
  })
  readonly catchAll = computed(
    () => this.assignment() === 'always' && !this.conditions().length
  )
  readonly errorTexts = computed(() => texts(this.errors()?.['rule']))
  /** Incomplete conditions have a note of their own */
  readonly otherErrors = computed(() =>
    this.conditions().some(isIncomplete) ? [] : this.errorTexts()
  )

  private changed: (value: StoragePathRuleChange | null) => void = () => {}
  touched: () => void = () => {}

  ngOnInit() {
    this.sourcesService.storagePathTargets().subscribe({
      next: ({ storage_paths }) => {
        const id = this.storagePathId()
        const target = storage_paths.find((path) => path.id === id)
        if (id && !target?.rule) return
        if (target) {
          this.enabled.set(target.rule.enabled)
          this.assignment.set(target.rule.assignment)
          this.conditions.set(
            toConditions(target.rule.filter).map((c) => this.prepare(c))
          )
          this.unreachable.set(unreachable(inOrder(storage_paths)).has(id))
        }
        this.loaded.set(true)
        // a new storage path gets the rule it is shown with
        if (target) this.changed({})
        else this.report()
      },
      error: () => {},
    })
  }

  isText = (kind: ConditionKind) => TEXT_KINDS.includes(kind)
  isObject = (kind: ConditionKind) => OBJECT_KINDS.includes(kind)
  isTags = (kind: ConditionKind) => TAG_KINDS.includes(kind)

  label(kind: ConditionKind): string {
    return CONDITION_KINDS.find(({ id }) => id === kind).label
  }

  incomplete(condition: Condition): boolean {
    return !!this.errorTexts().length && isIncomplete(condition)
  }

  setEnabled(enabled: boolean) {
    this.enabled.set(enabled)
    this.report()
  }

  setAssignment(assignment: StoragePathAssignment) {
    this.assignment.set(assignment)
    this.report()
  }

  add(kind: ConditionKind) {
    this.conditions.update((all) => [...all, this.prepare(newCondition(kind))])
    this.report()
  }

  remove(kind: ConditionKind) {
    this.conditions.update((all) => all.filter((c) => c.kind !== kind))
    this.report()
  }

  setValue(kind: ConditionKind, value: unknown) {
    this.conditions.update((all) =>
      all.map((c) => (c.kind === kind ? { ...c, value } : c))
    )
    this.report()
  }

  /** Part of a value with several parts. */
  patchValue(line: Line, part: Record<string, unknown>) {
    this.setValue(line.kind, { ...line.value, ...part })
  }

  private report() {
    let conditions = this.conditions()
    // Not checked while it is off, so nothing has to be complete
    if (!this.enabled()) conditions = conditions.filter((c) => !isIncomplete(c))
    this.changed({
      enabled: this.enabled(),
      assignment: this.assignment(),
      filter: toFilter(conditions),
    })
  }

  private prepare(condition: Condition): Line {
    const { kind, value } = condition
    if (this.isObject(kind)) this.loadItems(kind)
    if (kind !== 'custom_fields') return condition
    const query = new CustomFieldQueriesModel()
    if (value) {
      query.queries = [new CustomFieldQueryExpression(JSON.parse(value))]
    } else {
      query.addInitialAtom()
    }
    query.changed.pipe(takeUntilDestroyed(this.destroyRef)).subscribe(() => {
      this.setValue(
        kind,
        query.isValid() ? JSON.stringify(query.queries[0].serialize()) : ''
      )
    })
    return { ...condition, query }
  }

  private loadItems(kind: ConditionKind) {
    if (this.items()[kind]) return
    const items: Observable<Item[]> =
      kind === 'owners'
        ? this.userService
            .listAll()
            .pipe(
              map(({ results }) =>
                results.map(({ id, username }) => ({ id, name: username }))
              )
            )
        : (kind === 'correspondents'
            ? this.correspondentService
            : this.documentTypeService
          )
            .listAll()
            .pipe(map(({ results }) => results as Item[]))
    items.subscribe({
      next: (list) => this.items.update((all) => ({ ...all, [kind]: list })),
      error: () => {},
    })
  }

  // the dialog only reads the value
  writeValue() {}

  registerOnChange(fn: (value: StoragePathRuleChange | null) => void) {
    this.changed = fn
  }

  registerOnTouched(fn: () => void) {
    this.touched = fn
  }

  setDisabledState(disabled: boolean) {
    this.disabled.set(disabled)
  }
}

/** The messages of a nested error response. */
function texts(error: unknown): string[] {
  if (!error) return []
  if (typeof error === 'string') return [error]
  return [...new Set(Object.values(error).flatMap((e) => texts(e)))]
}
