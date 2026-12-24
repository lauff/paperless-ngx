import { TestBed } from '@angular/core/testing'
import { of, Subject, throwError } from 'rxjs'
import { DocumentSources } from '../data/sources'
import { SourcesDocumentStateService } from './sources-document-state.service'
import { SourcesService } from './sources.service'

const indexed: DocumentSources = {
  document: 7,
  external: true,
  indexed: true,
  blocked_operations: ['edit_pdf', 'remove_password', 'rotate'],
  locations: [],
  file_operation: null,
}

const storedWithLocation: DocumentSources = {
  ...indexed,
  document: 8,
  indexed: false,
  blocked_operations: [],
}

const upstream: DocumentSources = {
  ...storedWithLocation,
  document: 9,
  external: false,
}

describe('SourcesDocumentStateService', () => {
  let service: SourcesDocumentStateService
  let documentSources: jest.Mock

  beforeEach(() => {
    documentSources = jest.fn((id: number) =>
      of({ 7: indexed, 8: storedWithLocation, 9: upstream }[id])
    )
    TestBed.configureTestingModule({
      providers: [{ provide: SourcesService, useValue: { documentSources } }],
    })
    service = TestBed.inject(SourcesDocumentStateService)
  })

  it('loads once per document and caches the answer', () => {
    expect(service.get(7)).toEqual(indexed)
    expect(service.get(7)).toEqual(indexed)
    expect(service.blocks(7, 'edit_pdf')).toBe(true)
    expect(documentSources).toHaveBeenCalledTimes(1)
    expect(documentSources).toHaveBeenCalledWith(7)
  })

  it('does nothing without a document id', () => {
    expect(service.get(undefined)).toBeNull()
    expect(service.blocks(undefined, 'edit_pdf')).toBe(false)
    expect(service.deleteNote(undefined)).toBe('')
    expect(documentSources).not.toHaveBeenCalled()
  })

  it('blocks only the operations the backend lists', () => {
    expect(service.blocks(7, 'remove_password')).toBe(true)
    expect(service.blocks(7, 'delete')).toBe(false)
    expect(service.blockedHint(7, 'edit_pdf')).toContain('never changed')
    expect(service.blockedHint(7, 'delete')).toBeNull()
  })

  it('never blocks documents with a stored original', () => {
    expect(service.blocks(8, 'edit_pdf')).toBe(false)
    expect(service.blockedHint(8, 'edit_pdf')).toBeNull()
  })

  it('adds the delete note for documents with locations only', () => {
    expect(service.deleteNote(7)).toMatch(/^ .*stays untouched in its source/)
    expect(service.deleteNote(8)).toContain('stays untouched')
    expect(service.deleteNote(9)).toBe('')
  })

  it('treats errors as upstream documents', () => {
    documentSources.mockReturnValue(throwError(() => new Error('404')))
    expect(service.get(11)).toBeNull()
    expect(service.blocks(11, 'edit_pdf')).toBe(false)
    expect(service.deleteNote(11)).toBe('')
  })

  it('answers "not blocked" until the state has loaded', () => {
    const pending = new Subject<DocumentSources>()
    documentSources.mockReturnValue(pending)
    expect(service.blocks(12, 'edit_pdf')).toBe(false)
    pending.next({ ...indexed, document: 12 })
    expect(service.blocks(12, 'edit_pdf')).toBe(true)
  })

  it('refresh reloads a document', () => {
    service.get(7)
    service.refresh(7)
    expect(documentSources).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['recycle_bin', 'recycle bin'],
    ['trash_folder', 'trash folder'],
    ['gone', 'for good'],
    ['keep', 'stays untouched'],
  ])('says where the file goes when deleting: %s', (on_delete, text) => {
    documentSources.mockReturnValue(of({ ...indexed, on_delete }))
    expect(service.deleteNote(7)).toContain(text)
  })
})
