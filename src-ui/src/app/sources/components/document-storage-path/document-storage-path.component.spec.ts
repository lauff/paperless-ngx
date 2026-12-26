import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { DocumentStoragePath } from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'
import { DocumentStoragePathComponent } from './document-storage-path.component'

const state = (
  values: Partial<DocumentStoragePath> = {}
): DocumentStoragePath => ({
  mode: 'automatic',
  storage_path: 1,
  assigned_by: 'always',
  waiting: false,
  result: 1,
  result_name: 'Taxes',
  ...values,
})

describe('DocumentStoragePathComponent', () => {
  let fixture: ComponentFixture<DocumentStoragePathComponent>
  let service: SourcesService
  let load: jest.SpyInstance

  const text = (css: string) =>
    (fixture.nativeElement as HTMLElement).querySelector(css)?.textContent
  const button = () =>
    (fixture.nativeElement as HTMLElement).querySelector<HTMLButtonElement>(
      '.switch-mode'
    )

  function create(answer: DocumentStoragePath, inputs: object = {}) {
    load.mockReturnValue(of(answer))
    fixture = TestBed.createComponent(DocumentStoragePathComponent)
    set({
      documentId: 7,
      saved: { storage_path: answer.storage_path },
      selected: answer.storage_path,
      canChange: true,
      ...inputs,
    })
  }

  function set(inputs: object) {
    for (const [name, value] of Object.entries(inputs)) {
      fixture.componentRef.setInput(name, value)
    }
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [DocumentStoragePathComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    load = jest.spyOn(service, 'documentStoragePath')
  })

  it('switches between automatic and fixed', () => {
    create(state())
    expect(text('.path-automatic')).toContain('follows the rules')
    expect(text('.path-next')).toBeUndefined()
    const mode = jest
      .spyOn(service, 'setDocumentStoragePathMode')
      .mockReturnValueOnce(of(state({ mode: 'fixed', result: null })))
      .mockReturnValueOnce(throwError(() => new Error('no')))
    button().click()
    fixture.detectChanges()
    expect(mode).toHaveBeenLastCalledWith(7, 'fixed')
    expect(text('.path-fixed')).toContain('do not change it')
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    button().click()
    expect(mode).toHaveBeenLastCalledWith(7, 'automatic')
    expect(error).toHaveBeenCalled()
  })

  it('shows what the rules would assign', () => {
    create(state({ result: 2, result_name: 'House', waiting: true }))
    expect(text('.path-next')).toContain('inbox tag is removed: House')
    create(state({ result: 2, result_name: 'House' }))
    expect(text('.path-next')).toContain('next change: House')
    create(state(), { canChange: false })
    expect(button()).toBeNull()
  })

  it('says that a choice fixes the storage path, until it is saved', () => {
    create(state({ storage_path: null, result: null, result_name: '' }))
    set({ selected: 2 })
    expect(text('.path-unsaved')).toContain('as soon as you save')
    expect(button()).toBeNull()
    load.mockReturnValue(
      of(state({ storage_path: 2, mode: 'fixed', result: null }))
    )
    set({ saved: { storage_path: 2 } })
    expect(text('.path-fixed')).toBeDefined()
    expect(load).toHaveBeenCalledTimes(2)
  })

  it('shows nothing without access', () => {
    create(state())
    load.mockReturnValue(throwError(() => ({ status: 403 })))
    set({ documentId: 8 })
    expect(text('.document-storage-path')).toBeUndefined()
    set({ documentId: undefined })
    expect(load).toHaveBeenCalledTimes(2)
  })
})
