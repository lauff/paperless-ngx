import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { NEVER, of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { RemovalSummary, RemovalTarget } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { RemoveSourceDialogComponent } from './remove-source-dialog.component'

const target: RemovalTarget = { type: 'drive', id: 10, name: 'Invoices' }
const summary: RemovalSummary = {
  documents_only_here: 12,
  documents_stored: 4,
  can_delete_documents: true,
}

describe('RemoveSourceDialogComponent', () => {
  let fixture: ComponentFixture<RemoveSourceDialogComponent>
  let component: RemoveSourceDialogComponent
  let service: SourcesService
  let toast: ToastService
  let close: jest.SpyInstance
  let removed: jest.Mock

  function create(result: RemovalSummary | Error | null = summary) {
    jest
      .spyOn(service, 'removalSummary')
      .mockReturnValue(
        result === null
          ? NEVER
          : result instanceof Error
            ? throwError(() => result)
            : of(result)
      )
    fixture = TestBed.createComponent(RemoveSourceDialogComponent)
    component = fixture.componentInstance
    component.target.set(target)
    component.title.set('Remove source')
    component.question.set('Remove "Invoices" from Paperless?')
    removed = jest.fn()
    component.removed.subscribe(removed)
    fixture.detectChanges()
  }

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const text = () => fixture.nativeElement.textContent as string

  function check(checked: boolean) {
    const box = query('.delete-documents').nativeElement as HTMLInputElement
    box.checked = checked
    box.dispatchEvent(new Event('change'))
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [RemoveSourceDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
  })

  it('shows the affected documents; deleting them is off by default', () => {
    create()
    expect(service.removalSummary).toHaveBeenCalledWith(target)
    expect(text()).toContain('Remove "Invoices" from Paperless?')
    expect(text()).toContain('not touched')
    expect(query('.only-here').nativeElement.textContent).toContain('12')
    expect(query('.kept').nativeElement.textContent).toContain('4')
    expect(query('.delete-documents').nativeElement.checked).toBe(false)
    expect(text()).toContain('without an original')

    const remove = jest.spyOn(service, 'remove').mockReturnValue(of(null))
    const info = jest.spyOn(toast, 'showInfo')
    query('.confirm-remove').nativeElement.click()
    expect(remove).toHaveBeenCalledWith(target, false)
    expect(info).not.toHaveBeenCalled()
    expect(close).toHaveBeenCalled()
    expect(removed).toHaveBeenCalled()
  })

  it('lists storage paths that point to the source', () => {
    create({ ...summary, storage_paths: ['Invoices', 'Taxes'] })
    expect(
      query('.affected-storage-paths').nativeElement.textContent
    ).toContain('Invoices, Taxes')
    create({ ...summary, storage_paths: [] })
    expect(query('.affected-storage-paths')).toBeNull()
  })

  it('removes the documents as well when chosen', () => {
    create()
    check(true)
    expect(text()).toContain('trash')
    expect(query('.confirm-remove').nativeElement.textContent).toContain(
      'delete documents'
    )
    check(false)
    expect(component.deleteDocuments()).toBe(false)
    check(true)
    const remove = jest.spyOn(service, 'remove').mockReturnValue(of({}))
    const info = jest.spyOn(toast, 'showInfo')
    query('.confirm-remove').nativeElement.click()
    expect(remove).toHaveBeenCalledWith(target, true)
    expect(info).toHaveBeenCalledWith(expect.stringContaining('Invoices'))
    expect(removed).toHaveBeenCalled()
  })

  it('offers nothing to delete when no document loses its original', () => {
    create({ ...summary, documents_only_here: 0, documents_stored: 3 })
    expect(query('.delete-documents')).toBeNull()
    expect(query('.kept').nativeElement.textContent).toContain('3')
    expect(query('.confirm-remove').nativeElement.disabled).toBe(false)
  })

  it('disables the option without permission', () => {
    create({ ...summary, can_delete_documents: false })
    expect(query('.delete-documents').nativeElement.disabled).toBe(true)
    expect(query('.delete-hint').nativeElement.textContent).toContain(
      'permission'
    )
    expect(query('.confirm-remove').nativeElement.disabled).toBe(false)
  })

  it('waits for the numbers', () => {
    create(null)
    expect(query('.summary-loading')).not.toBeNull()
    expect(query('.confirm-remove').nativeElement.disabled).toBe(true)
  })

  it('still removes the source when the numbers are not available', () => {
    create(new Error('500'))
    expect(query('.summary-failed')).not.toBeNull()
    expect(query('.delete-documents')).toBeNull()
    const remove = jest.spyOn(service, 'remove').mockReturnValue(of(null))
    query('.confirm-remove').nativeElement.click()
    expect(remove).toHaveBeenCalledWith(target, false)
  })

  it('stays open on errors and sends only one request at a time', () => {
    create()
    const remove = jest.spyOn(service, 'remove').mockReturnValue(NEVER)
    component.confirm()
    component.confirm()
    expect(remove).toHaveBeenCalledTimes(1)
    component.saving.set(false)
    remove.mockReturnValue(throwError(() => new Error('500')))
    const error = jest.spyOn(toast, 'showError')
    component.confirm()
    expect(error).toHaveBeenCalled()
    expect(component.saving()).toBe(false)
    expect(close).not.toHaveBeenCalled()
    expect(removed).not.toHaveBeenCalled()
  })
})
