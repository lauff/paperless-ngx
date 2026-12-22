import { signal } from '@angular/core'
import {
  FilterableDropdownSelectionModel,
  LogicalOperator,
} from 'src/app/components/common/filterable-dropdown/filterable-dropdown.component'
import { ToggleableItemState } from 'src/app/components/common/filterable-dropdown/toggleable-dropdown-button/toggleable-dropdown-button.component'
import { FilterRule } from 'src/app/data/filter-rule'
import { MatchingModel } from 'src/app/data/matching-model'
import {
  FILTER_IS_INDEXED,
  FILTER_SOURCE_DRIVE_ALL,
  FILTER_SOURCE_DRIVE_ANY,
  FILTER_SOURCE_DRIVE_NONE,
  FILTER_SOURCE_PATH,
  SOURCES_FILTER_RULE_TYPE_IDS,
} from '../../data/source-filter'

/**
 * Selection of the document list's source filter (#142). Works like the tag
 * filter: several sources combined with "all" or "any", excluded sources,
 * and a "Not indexed" entry (documents without a source, i.e. uploads that
 * only live in Paperless' own storage). Excluding that entry means "indexed
 * from any source". Also holds the text of the source path filter (#169),
 * which the filter bar shows as its own dropdown.
 */
export class SourceFilterSelectionModel extends FilterableDropdownSelectionModel {
  /** Rules applied before the drives were loaded, kept until then. */
  private pendingRules: FilterRule[] = []
  // A signal, so templates reading `hasDrives` update once drives arrive
  private readonly loaded = signal(false)

  /** Text or pattern the source path has to match, as typed. */
  readonly path = signal('')

  private renamedFrom: MatchingModel[] = null
  private renamed: MatchingModel[] = []

  constructor() {
    super(true)
  }

  // The upstream model names its null entry "Not assigned".
  override get items(): MatchingModel[] {
    const items = super.items
    if (items !== this.renamedFrom) {
      this.renamedFrom = items
      this.renamed = items.map((item) =>
        item.id === null
          ? {
              ...item,
              name: $localize`:@@sources.filter.notIndexed:Not indexed`,
            }
          : item
      )
    }
    return this.renamed
  }

  override set items(items: MatchingModel[]) {
    super.items = items
  }

  /** Called once the drives are known. */
  setDrives(drives: MatchingModel[]) {
    this.items = drives
    this.loaded.set(true)
    this.pendingRules = []
  }

  get hasDrives(): boolean {
    return this.loaded() && this.items.some((item) => item.id !== null)
  }

  /** Take over the source rules of `rules`, ignore all others. */
  applyRules(rules: FilterRule[]) {
    this.clear(false)
    const path =
      rules.find((rule) => rule.rule_type === FILTER_SOURCE_PATH)?.value ?? ''
    // Keep what is being typed when only surrounding spaces differ
    if (path !== this.path().trim()) this.path.set(path)
    const own = rules.filter(
      (rule) =>
        rule.rule_type !== FILTER_SOURCE_PATH &&
        SOURCES_FILTER_RULE_TYPE_IDS.includes(rule.rule_type)
    )
    if (!this.loaded()) this.pendingRules = own
    for (const rule of own) {
      switch (rule.rule_type) {
        case FILTER_SOURCE_DRIVE_ALL:
          this.logicalOperator = LogicalOperator.And
          this.set(+rule.value, ToggleableItemState.Selected, false)
          break
        case FILTER_SOURCE_DRIVE_ANY:
          this.logicalOperator = LogicalOperator.Or
          this.set(+rule.value, ToggleableItemState.Selected, false)
          break
        case FILTER_SOURCE_DRIVE_NONE:
          this.set(+rule.value, ToggleableItemState.Excluded, false)
          break
        case FILTER_IS_INDEXED:
          if (rule.value === 'false' || rule.value === '0') {
            this.set(null, ToggleableItemState.Selected, false)
          } else {
            this.set(null, ToggleableItemState.Excluded, false)
          }
          break
      }
    }
    this.apply()
  }

  /** The source rules for the current selection and path. */
  toRules(): FilterRule[] {
    const path = this.path().trim()
    return path
      ? [...this.driveRules(), { rule_type: FILTER_SOURCE_PATH, value: path }]
      : this.driveRules()
  }

  private driveRules(): FilterRule[] {
    if (!this.loaded()) return [...this.pendingRules]
    if (this.isNoneSelected()) {
      return [{ rule_type: FILTER_IS_INDEXED, value: 'false' }]
    }
    const rules: FilterRule[] = []
    const selectedType =
      this.logicalOperator === LogicalOperator.And
        ? FILTER_SOURCE_DRIVE_ALL
        : FILTER_SOURCE_DRIVE_ANY
    for (const item of this.getSelectedItems()) {
      if (item.id !== null) {
        rules.push({ rule_type: selectedType, value: item.id.toString() })
      }
    }
    for (const item of this.getExcludedItems()) {
      rules.push(
        item.id === null
          ? { rule_type: FILTER_IS_INDEXED, value: 'true' }
          : { rule_type: FILTER_SOURCE_DRIVE_NONE, value: item.id.toString() }
      )
    }
    return rules
  }
}
