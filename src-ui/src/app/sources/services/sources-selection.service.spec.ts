import { signal } from '@angular/core'
import { TestBed } from '@angular/core/testing'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { of, Subject, throwError } from 'rxjs'
import { FilenameDatesDialogComponent } from '../components/filename-dates-dialog/filename-dates-dialog.component'
import { IgnoreFilesDialogComponent } from '../components/ignore-files-dialog/ignore-files-dialog.component'
import { StorageMovesDialogComponent } from '../components/storage-moves-dialog/storage-moves-dialog.component'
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

  it('does not ask on close or for an empty selection', () => {
    service.check(false, new Set([100]))
    service.check(true, new Set())
    service.check(true, undefined)
    expect(indexedDocuments).not.toHaveBeenCalled()
  })

  it('does not check the documents of "select all" or huge selections', () => {
    service.check(true, new Set([100]), true)
    expect(service.blocks(new Set([100]), 'rotate', true)).toBe(false)
    const huge = new Set(
      Array.from({ length: MAX_CHECKED_SELECTION + 1 }, (_, i) => i)
    )
    service.check(true, huge)
    expect(service.blocks(huge, 'rotate')).toBe(false)
    expect(indexedDocuments.mock.calls).toEqual([[[]], [[]]])
  })

  it('offers "Move to storage path" where it can have an effect', () => {
    expect(service.canMove()).toBe(false)
    indexedDocuments.mockReturnValue(
      of({ indexed: [], blocked_operations: [], can_move_files: true })
    )
    service.check(true, new Set([1]))
    expect(service.canMove()).toBe(true)
    indexedDocuments.mockReturnValue(
      of({ indexed: [], blocked_operations: [] })
    )
    service.check(true, undefined, true)
    expect(service.canMove()).toBe(false)

    const load = jest.fn()
    const open = jest
      .spyOn(TestBed.inject(NgbModal), 'open')
      .mockReturnValue({ componentInstance: { load } } as any)
    service.openMoveDialog({ documents: [1] })
    expect(open).toHaveBeenCalledWith(
      StorageMovesDialogComponent,
      expect.anything()
    )
    expect(load).toHaveBeenCalledWith({ documents: [1] })
  })

  it('opens the dialog for dates from file names', () => {
    const load = jest.fn()
    const open = jest
      .spyOn(TestBed.inject(NgbModal), 'open')
      .mockReturnValue({ componentInstance: { load } } as any)
    service.openDatesDialog({ documents: [1] })
    expect(open).toHaveBeenCalledWith(
      FilenameDatesDialogComponent,
      expect.anything()
    )
    expect(load).toHaveBeenCalledWith({ documents: [1] })
  })

  it('offers "Ignore files" if there are sources', () => {
    expect(service.canIgnore()).toBe(false)
    indexedDocuments.mockReturnValue(
      of({ indexed: [], blocked_operations: [], can_ignore_files: true })
    )
    service.check(true, new Set([1]))
    expect(service.canIgnore()).toBe(true)

    const load = jest.fn()
    const open = jest
      .spyOn(TestBed.inject(NgbModal), 'open')
      .mockReturnValue({ componentInstance: { load } } as any)
    service.openIgnoreDialog({ documents: [1] })
    expect(open).toHaveBeenCalledWith(
      IgnoreFilesDialogComponent,
      expect.anything()
    )
    expect(load).toHaveBeenCalledWith({ documents: [1] })
  })

  it('opens the dialog that sets documents back to automatic', () => {
    const load = jest.fn()
    jest
      .spyOn(TestBed.inject(NgbModal), 'open')
      .mockReturnValue({ componentInstance: { load } } as any)
    service.openChecksDialog({ documents: [1] })
    expect(load).toHaveBeenCalledWith({ documents: [1] }, true)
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

  describe('deleting', () => {
    const note = (
      answer: Partial<IndexedDocuments>,
      selected = new Set([1, 100]),
      all = false
    ) => {
      indexedDocuments.mockReturnValue(
        of({ indexed: [], blocked_operations: [], ...answer })
      )
      const dialog = { message: 'Before.', buttonsEnabled: signal(true) }
      service.noteDeletion(dialog as any, selected, all)
      expect(dialog.buttonsEnabled()).toBe(true)
      return dialog.message
    }

    it('says how many files are deleted as well', () => {
      expect(note({})).toBe('Before.')
      expect(note({ deleted_with_file: [1, 100], deleted_for_good: [] })).toBe(
        'Before. Files that are deleted in their sources as well: 2.'
      )
      expect(
        note({ deleted_with_file: [1, 100], deleted_for_good: [100] })
      ).toContain('for good without a recycle bin: 1.')
      expect(indexedDocuments).toHaveBeenLastCalledWith([1, 100])
    })

    it('warns in general if the selection is not known', () => {
      const text = 'Files in sources with the mode'
      expect(note({ sources_delete_files: true }, new Set(), true)).toContain(
        text
      )
      expect(indexedDocuments).toHaveBeenLastCalledWith([])
      expect(note({ sources_delete_files: false }, new Set(), true)).toBe(
        'Before.'
      )
      const huge = new Set(
        Array.from({ length: MAX_CHECKED_SELECTION + 1 }, (_, i) => i)
      )
      expect(note({ sources_delete_files: true }, huge)).toContain(text)
    })

    it('waits for the answer, but not after an error', () => {
      const answer = new Subject<IndexedDocuments>()
      indexedDocuments.mockReturnValue(answer)
      const dialog = { message: 'Before.', buttonsEnabled: signal(true) }
      service.noteDeletion(dialog as any, new Set([1]))
      expect(dialog.buttonsEnabled()).toBe(false)
      answer.error(new Error('no'))
      expect(dialog.buttonsEnabled()).toBe(true)
      expect(dialog.message).toBe('Before.')
    })
  })
})
