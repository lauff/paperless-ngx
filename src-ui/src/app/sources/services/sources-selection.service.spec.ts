import { TestBed } from '@angular/core/testing'
import { of, Subject, throwError } from 'rxjs'
import { IndexedDocuments } from '../data/sources'
import {
  MAX_CHECKED_SELECTION,
  SourcesSelectionService,
} from './sources-selection.service'
import { SourcesService } from './sources.service'

const BLOCKED = ['merge', 'merge_as_versions', 'rotate']

describe('SourcesSelectionService', () => {
  let service: SourcesSelectionService
  let indexedDocuments: jest.Mock

  beforeEach(() => {
    indexedDocuments = jest.fn((ids: number[]) =>
      of<IndexedDocuments>({
        indexed: ids.filter((id) => id >= 100),
        blocked_operations: BLOCKED,
      })
    )
    TestBed.configureTestingModule({
      providers: [{ provide: SourcesService, useValue: { indexedDocuments } }],
    })
    service = TestBed.inject(SourcesSelectionService)
  })

  it('blocks nothing and asks nothing before the menu opens', () => {
    expect(service.blocks(new Set([100]), 'rotate')).toBe(false)
    expect(indexedDocuments).not.toHaveBeenCalled()
  })

  it('blocks operations when the selection contains an indexed document', () => {
    const selected = new Set([3, 100, 1])
    service.check(true, selected)
    expect(indexedDocuments).toHaveBeenCalledWith([1, 3, 100])
    expect(service.blocks(selected, 'rotate')).toBe(true)
    expect(service.blocks(selected, 'merge')).toBe(true)
    expect(service.blocks(selected, 'reprocess')).toBe(false)
    expect(service.blockedHint(selected, 'rotate')).toContain('never changes')
    expect(service.blockedHint(selected, 'reprocess')).toBeNull()
  })

  it('allows everything for upstream documents', () => {
    const selected = new Set([1, 2])
    service.check(true, selected)
    expect(service.blocks(selected, 'rotate')).toBe(false)
    expect(service.blockedHint(selected, 'rotate')).toBeNull()
  })

  it('asks once per selection and again after it changes in place', () => {
    const selected = new Set([1])
    service.check(true, selected)
    service.check(true, selected)
    expect(indexedDocuments).toHaveBeenCalledTimes(1)
    selected.add(100)
    // stale answer is not applied to the changed selection
    expect(service.blocks(selected, 'rotate')).toBe(false)
    service.check(true, selected)
    expect(service.blocks(selected, 'rotate')).toBe(true)
    expect(indexedDocuments).toHaveBeenCalledTimes(2)
  })

  it('does not ask on close, for empty, "select all" or huge selections', () => {
    service.check(false, new Set([100]))
    service.check(true, new Set())
    service.check(true, undefined)
    service.check(true, new Set([100]), true)
    expect(service.blocks(new Set([100]), 'rotate', true)).toBe(false)
    const huge = new Set(
      Array.from({ length: MAX_CHECKED_SELECTION + 1 }, (_, i) => i + 100)
    )
    service.check(true, huge)
    expect(service.blocks(huge, 'rotate')).toBe(false)
    expect(indexedDocuments).not.toHaveBeenCalled()
  })

  it('ignores an answer for an outdated selection', () => {
    const first = new Subject<IndexedDocuments>()
    indexedDocuments.mockReturnValueOnce(first)
    service.check(true, new Set([100]))
    service.check(true, new Set([1]))
    first.next({ indexed: [100], blocked_operations: BLOCKED })
    expect(service.blocks(new Set([1]), 'rotate')).toBe(false)
    expect(service.blocks(new Set([100]), 'rotate')).toBe(false)
  })

  it('leaves the backend to decide on errors and asks again later', () => {
    indexedDocuments.mockReturnValueOnce(throwError(() => new Error('500')))
    const selected = new Set([100])
    service.check(true, selected)
    expect(service.blocks(selected, 'rotate')).toBe(false)
    service.check(true, selected)
    expect(service.blocks(selected, 'rotate')).toBe(true)
  })
})
