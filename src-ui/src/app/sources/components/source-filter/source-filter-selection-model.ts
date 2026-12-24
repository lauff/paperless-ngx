import { signal } from '@angular/core'
import {
  FilterableDropdownSelectionModel,
  Intersection,
} from 'src/app/components/common/filterable-dropdown/filterable-dropdown.component'
import { ToggleableItemState } from 'src/app/components/common/filterable-dropdown/toggleable-dropdown-button/toggleable-dropdown-button.component'
import { FilterRule } from 'src/app/data/filter-rule'
import { NEGATIVE_NULL_FILTER_VALUE } from 'src/app/data/filter-rule-type'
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
 * Selection of the document list's source filter (#142). A document has only
 * one file (#188), so it works like the correspondent filter: in any of the
 * selected sources, or in none of them. The entry "Not indexed" stands for
 * documents without a source, i.e. uploads that only live in Paperless' own
 * storage; excluding it means "indexed from any source". Also holds the text of the source path filter (#169),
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

  // The upstream model names its null entry "Not assigned".
  override get items(): MatchingModel[] {
    const items = super.items
    if (items !== this.renamedFrom) {
      this.renamedFrom = items
      this.renamed = items.map((item) =>
        isNotIndexed(item)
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
    return this.loaded() && this.items.some((item) => !isNotIndexed(item))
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
        case FILTER_SOURCE_DRIVE_ALL: // from old links
        case FILTER_SOURCE_DRIVE_ANY:
          this.set(+rule.value, ToggleableItemState.Selected, false)
          break
        case FILTER_SOURCE_DRIVE_NONE:
          this.set(+rule.value, ToggleableItemState.Excluded, false)
          break
        case FILTER_IS_INDEXED:
          if (rule.value === 'false' || rule.value === '0') {
            this.set(null, ToggleableItemState.Selected, false)
          } else {
            this.set(
              NEGATIVE_NULL_FILTER_VALUE,
              ToggleableItemState.Excluded,
              false
            )
          }
          break
      }
    }
    if (this.selectionSize()) {
      // A file in a selected source is in no other one: exclusions add nothing
      for (const item of own.filter(isExclusion)) {
        this.set(excludedId(item), ToggleableItemState.NotSelected, false)
      }
    } else if (own.length) {
      this.intersection = Intersection.Exclude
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
    if (this.get(null) === ToggleableItemState.Selected) {
      return [{ rule_type: FILTER_IS_INDEXED, value: 'false' }]
    }
    return [
      ...this.getSelectedItems().map((item) => ({
        rule_type: FILTER_SOURCE_DRIVE_ANY,
        value: item.id.toString(),
      })),
      ...this.getExcludedItems().map((item) =>
        isNotIndexed(item)
          ? { rule_type: FILTER_IS_INDEXED, value: 'true' }
          : { rule_type: FILTER_SOURCE_DRIVE_NONE, value: item.id.toString() }
      ),
    ]
  }
}

/** The entry for documents without a source; its ID differs when excluded. */
function isNotIndexed(item: MatchingModel): boolean {
  return item.id === null || item.id === NEGATIVE_NULL_FILTER_VALUE
}

function isExclusion(rule: FilterRule): boolean {
  return (
    rule.rule_type === FILTER_SOURCE_DRIVE_NONE ||
    (rule.rule_type === FILTER_IS_INDEXED &&
      rule.value !== 'false' &&
      rule.value !== '0')
  )
}

function excludedId(rule: FilterRule): number {
  return rule.rule_type === FILTER_IS_INDEXED
    ? NEGATIVE_NULL_FILTER_VALUE
    : +rule.value
}
