import { Intersection } from 'src/app/components/common/filterable-dropdown/filterable-dropdown.component'
import { ToggleableItemState } from 'src/app/components/common/filterable-dropdown/toggleable-dropdown-button/toggleable-dropdown-button.component'
import {
  FILTER_HAS_TAGS_ALL,
  NEGATIVE_NULL_FILTER_VALUE,
} from 'src/app/data/filter-rule-type'
import {
  FILTER_IS_INDEXED,
  FILTER_SOURCE_DRIVE_ALL,
  FILTER_SOURCE_DRIVE_ANY,
  FILTER_SOURCE_DRIVE_NONE,
  FILTER_SOURCE_PATH,
} from '../../data/source-filter'
import { SourceFilterSelectionModel } from './source-filter-selection-model'

const drives = [
  { id: 1, name: 'Business' },
  { id: 2, name: 'Private' },
  { id: 3, name: 'Scans' },
]

function loaded(): SourceFilterSelectionModel {
  const model = new SourceFilterSelectionModel()
  model.setDrives(drives)
  return model
}

describe('SourceFilterSelectionModel', () => {
  it('names the null entry "Not indexed"', () => {
    const model = loaded()
    expect(model.items[0]).toEqual({ id: null, name: 'Not indexed' })
    expect(model.items.map((i) => i.id)).toEqual([null, 1, 2, 3])
    // stable identity between reads (change detection)
    expect(model.items).toBe(model.items)
  })

  it('has drives only after loading non-empty drives', () => {
    const model = new SourceFilterSelectionModel()
    expect(model.hasDrives).toBe(false)
    model.setDrives([])
    expect(model.hasDrives).toBe(false)
    model.setDrives(drives)
    expect(model.hasDrives).toBe(true)
  })

  it('produces no rules without a selection', () => {
    expect(loaded().toRules()).toEqual([])
  })

  it('round-trips selected sources', () => {
    const rules = [
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '1' },
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '3' },
    ]
    const model = loaded()
    model.applyRules(rules)
    expect(model.intersection).toBe(Intersection.Include)
    expect(model.toRules()).toEqual(rules)
  })

  it('round-trips excluded sources', () => {
    const rules = [
      { rule_type: FILTER_SOURCE_DRIVE_NONE, value: '2' },
      { rule_type: FILTER_SOURCE_DRIVE_NONE, value: '3' },
    ]
    const model = loaded()
    model.applyRules(rules)
    expect(model.intersection).toBe(Intersection.Exclude)
    expect(model.toRules()).toEqual(rules)
    model.applyRules([])
    expect(model.intersection).toBe(Intersection.Include)
  })

  it('turns "in all of these sources" into "in any of these" (#188)', () => {
    const model = loaded()
    model.applyRules([
      { rule_type: FILTER_SOURCE_DRIVE_ALL, value: '1' },
      { rule_type: FILTER_SOURCE_DRIVE_ALL, value: '2' },
    ])
    expect(model.toRules()).toEqual([
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '1' },
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '2' },
    ])
  })

  it('drops exclusions that add nothing to a selection', () => {
    const model = loaded()
    const any = { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '1' }
    model.applyRules([
      any,
      { rule_type: FILTER_SOURCE_DRIVE_NONE, value: '2' },
      { rule_type: FILTER_IS_INDEXED, value: 'true' },
    ])
    expect(model.toRules()).toEqual([any])
  })

  it('maps "Not indexed" to is_indexed=false', () => {
    const model = loaded()
    model.set(null, ToggleableItemState.Selected, false)
    expect(model.toRules()).toEqual([
      { rule_type: FILTER_IS_INDEXED, value: 'false' },
    ])
    model.applyRules([{ rule_type: FILTER_IS_INDEXED, value: '0' }])
    expect(model.isNoneSelected()).toBe(true)
  })

  it('maps an excluded "Not indexed" to is_indexed=true', () => {
    const model = loaded()
    model.applyRules([{ rule_type: FILTER_IS_INDEXED, value: 'true' }])
    expect(model.intersection).toBe(Intersection.Exclude)
    expect(model.get(NEGATIVE_NULL_FILTER_VALUE)).toBe(
      ToggleableItemState.Excluded
    )
    expect(model.items[0].name).toBe('Not indexed')
    expect(model.hasDrives).toBe(true)
    expect(model.toRules()).toEqual([
      { rule_type: FILTER_IS_INDEXED, value: 'true' },
    ])
  })

  it('ignores other rules', () => {
    const model = loaded()
    model.applyRules([{ rule_type: FILTER_HAS_TAGS_ALL, value: '1' }])
    expect(model.toRules()).toEqual([])
  })

  it('keeps rules applied before the drives are loaded', () => {
    const model = new SourceFilterSelectionModel()
    const rules = [{ rule_type: FILTER_SOURCE_DRIVE_ANY, value: '2' }]
    model.applyRules([...rules, { rule_type: FILTER_HAS_TAGS_ALL, value: '1' }])
    expect(model.toRules()).toEqual(rules)
    model.setDrives(drives)
    expect(model.toRules()).toEqual(rules)
  })

  it('round-trips the path next to the sources', () => {
    const rules = [
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '2' },
      { rule_type: FILTER_SOURCE_PATH, value: '/Steuern/' },
    ]
    const early = new SourceFilterSelectionModel()
    early.applyRules(rules)
    expect(early.toRules()).toEqual(rules)
    const model = loaded()
    model.applyRules(rules)
    expect(model.path()).toBe('/Steuern/')
    expect(model.toRules()).toEqual(rules)
    // clearing the source selection keeps the path
    model.clear(false)
    expect(model.toRules()).toEqual([rules[1]])
    model.applyRules([])
    expect(model.path()).toBe('')
  })

  it('keeps a space that is being typed', () => {
    const model = loaded()
    model.path.set('Steuern ')
    model.applyRules(model.toRules())
    expect(model.path()).toBe('Steuern ')
  })

  it('clears earlier rules', () => {
    const model = loaded()
    model.applyRules([{ rule_type: FILTER_SOURCE_DRIVE_ANY, value: '2' }])
    model.applyRules([])
    expect(model.toRules()).toEqual([])
  })
})

describe('source filter rules in query params', () => {
  it('round-trips through the URL', async () => {
    const { convertToParamMap } = await import('@angular/router')
    const { filterRulesFromQueryParams, queryParamsFromFilterRules } =
      await import('src/app/utils/query-params')
    const rules = [
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '1' },
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '2' },
      { rule_type: FILTER_SOURCE_DRIVE_ALL, value: '3' },
      { rule_type: FILTER_SOURCE_DRIVE_NONE, value: '4' },
      { rule_type: FILTER_IS_INDEXED, value: 'false' },
      { rule_type: FILTER_SOURCE_PATH, value: '/a, b/**/c/' },
    ]
    const params = queryParamsFromFilterRules(rules)
    expect(params).toEqual({
      source_drive__id__in: '1,2',
      source_drive__id__all: '3',
      source_drive__id__none: '4',
      is_indexed: 0,
      source_path: '/a, b/**/c/',
    })
    const back = filterRulesFromQueryParams(
      convertToParamMap({ ...params, is_indexed: '0' })
    )
    expect(back).toEqual(expect.arrayContaining(rules))
    expect(back).toHaveLength(rules.length)
  })
})
