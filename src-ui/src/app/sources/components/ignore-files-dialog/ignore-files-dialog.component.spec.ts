import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { DocumentListViewService } from 'src/app/services/document-list-view.service'
import { ToastService } from 'src/app/services/toast.service'
import { IgnoreFilesPlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { IgnoreFilesDialogComponent } from './ignore-files-dialog.component'

const plan: IgnoreFilesPlan = {
  documents: [1, 2],
  not_in_source: 0,
  busy: 0,
  not_permitted: 0,
  trash_days: 30,
}

describe('IgnoreFilesDialogComponent', () => {
  let fixture: ComponentFixture<IgnoreFilesDialogComponent>
  let service: SourcesService
  const selectNone = jest.fn()

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const text = (css: string) => query(css)?.nativeElement.textContent.trim()

  function load(changes: Partial<IgnoreFilesPlan> = {}) {
    jest
      .spyOn(service, 'previewIgnoreFiles')
      .mockReturnValue(of({ ...plan, ...changes }))
    fixture.componentInstance.load({ documents: [1, 2, 3] })
    fixture.detectChanges()
  }

  beforeEach(() => {
    selectNone.mockClear()
    TestBed.configureTestingModule({
      imports: [IgnoreFilesDialogComponent],
      providers: [
        NgbActiveModal,
        { provide: DocumentListViewService, useValue: { selectNone } },
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    fixture = TestBed.createComponent(IgnoreFilesDialogComponent)
    fixture.detectChanges()
  })

  it('waits for the preview', () => {
    expect(query('.spinner-border')).not.toBeNull()
    expect(query('.start-ignoring').nativeElement.disabled).toBe(true)
  })

  it('says what happens to files and documents', () => {
    load()
    expect(text('.ignore-count')).toContain(': 2')
    expect(query('.files-stay')).not.toBeNull()
    expect(text('.documents-go')).toContain('30 days')
    for (const css of ['.not-in-source', '.files-busy', '.not-permitted']) {
      expect(query(css)).toBeNull()
    }
  })

  it('says what is left out', () => {
    load({ not_in_source: 3, busy: 4, not_permitted: 5 })
    expect(text('.not-in-source')).toContain('3')
    expect(text('.files-busy')).toContain('4')
    expect(text('.not-permitted')).toContain('5')
  })

  it('has nothing to start without files', () => {
    load({ documents: [], not_in_source: 3 })
    expect(query('.nothing-to-ignore')).not.toBeNull()
    expect(query('.files-stay')).toBeNull()
    expect(query('.start-ignoring').nativeElement.disabled).toBe(true)
  })

  it('ignores exactly the counted documents', () => {
    load()
    const ignore = jest
      .spyOn(service, 'ignoreFiles')
      .mockReturnValue(of({ count: 2 }))
    const close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    query('.start-ignoring').nativeElement.click()
    expect(ignore).toHaveBeenCalledWith([1, 2])
    expect(close).toHaveBeenCalledWith(2)
    expect(selectNone).toHaveBeenCalled()
    expect(info.mock.calls[0][0]).toContain(': 2.')
  })

  it('reports errors', () => {
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    jest
      .spyOn(service, 'previewIgnoreFiles')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.load({ documents: [1] })
    fixture.detectChanges()
    expect(query('.preview-failed')).not.toBeNull()
    load()
    jest
      .spyOn(service, 'ignoreFiles')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.start()
    expect(fixture.componentInstance.busy()).toBe(false)
    expect(selectNone).not.toHaveBeenCalled()
    expect(error).toHaveBeenCalledTimes(2)
  })
})
