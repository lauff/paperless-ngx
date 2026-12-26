import { DatePipe } from '@angular/common'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { FilenameDate, FilenameDatesPlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  DATES_PAGE_SIZE,
  FilenameDatesDialogComponent,
} from './filename-dates-dialog.component'

const change: FilenameDate = {
  document: 1,
  title: 'Bill',
  file_name: '20241226_Bill.pdf',
  old_date: '2020-01-01',
  new_date: '2024-12-26',
  changed_later: false,
  new_path: null,
}
const plan: FilenameDatesPlan = {
  changes: [change],
  not_permitted: 0,
  correct: 0,
  without_date: 0,
  history_known: true,
  starts_workflows: false,
  limit: 50,
}

describe('FilenameDatesDialogComponent', () => {
  let fixture: ComponentFixture<FilenameDatesDialogComponent>
  let service: SourcesService

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const all = (css: string) => fixture.debugElement.queryAll(By.css(css))
  const text = (css: string) => query(css)?.nativeElement.textContent.trim()

  function load(changes: Partial<FilenameDatesPlan> = {}) {
    jest
      .spyOn(service, 'previewFilenameDates')
      .mockReturnValue(of({ ...plan, ...changes }))
    fixture.componentInstance.load({ documents: [1, 2] })
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [FilenameDatesDialogComponent],
      providers: [
        NgbActiveModal,
        DatePipe,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    fixture = TestBed.createComponent(FilenameDatesDialogComponent)
    fixture.detectChanges()
  })

  it('waits for the preview', () => {
    expect(query('.spinner-border')).not.toBeNull()
    expect(query('.set-dates').nativeElement.disabled).toBe(true)
  })

  it('shows dates and only the notes that apply', () => {
    load()
    expect(text('.dates-count')).toContain(': 1.')
    expect(text('.date-change')).toContain('20241226_Bill.pdf')
    expect(text('.dates')).toMatch(/2020.*→.*2024/)
    for (const css of [
      '.include-changed',
      '.history-unknown',
      '.dates-moves',
      '.dates-workflows',
      '.dates-correct',
      '.without-date',
      '.not-permitted',
    ]) {
      expect(query(css)).toBeNull()
    }
  })

  it('says what else happens and what is left out', () => {
    load({
      changes: [
        { ...change, new_path: '/docs/2024/a.pdf' },
        { ...change, document: 2, new_path: '/docs/2024/b.pdf' },
      ],
      history_known: false,
      starts_workflows: true,
      limit: 1,
      correct: 3,
      without_date: 4,
      not_permitted: 5,
    })
    expect(text('.dates-moves')).toContain(': 2.')
    expect(query('.dates-confirm')).not.toBeNull()
    expect(text('.new-path')).toContain('/docs/2024/a.pdf')
    expect(query('.history-unknown')).not.toBeNull()
    expect(query('.dates-workflows')).not.toBeNull()
    expect(text('.dates-correct')).toContain('3')
    expect(text('.without-date')).toContain('4')
    expect(text('.not-permitted')).toContain('5')
    load({ changes: [{ ...change, new_path: '/x' }], limit: 0 })
    expect(query('.dates-confirm')).toBeNull()
  })

  it('leaves dates that were changed later alone unless asked', () => {
    load({
      changes: [
        change,
        { ...change, document: 2, changed_later: true, new_path: '/x' },
      ],
    })
    const start = jest
      .spyOn(service, 'setFilenameDates')
      .mockReturnValue(of({ count: 1 }))
    expect(all('.date-change')).toHaveLength(1)
    expect(query('.dates-moves')).toBeNull()
    query('.set-dates').nativeElement.click()
    expect(start).toHaveBeenLastCalledWith([1], false)

    fixture.componentInstance.busy.set(false)
    query('.include-changed').nativeElement.click()
    fixture.detectChanges()
    expect(all('.date-change')).toHaveLength(2)
    expect(all('.changed-later')).toHaveLength(1)
    expect(query('.dates-moves')).not.toBeNull()
    query('.set-dates').nativeElement.click()
    expect(start).toHaveBeenLastCalledWith([1, 2], true)
  })

  it('shows long lists step by step', () => {
    load({
      changes: Array.from({ length: DATES_PAGE_SIZE + 5 }, (_, document) => ({
        ...change,
        document,
      })),
    })
    expect(all('.date-change')).toHaveLength(DATES_PAGE_SIZE)
    query('.more-dates').nativeElement.click()
    fixture.detectChanges()
    expect(all('.date-change')).toHaveLength(DATES_PAGE_SIZE + 5)
    expect(query('.more-dates')).toBeNull()
  })

  it('has nothing to start without changes', () => {
    load({ changes: [] })
    expect(query('.no-dates')).not.toBeNull()
    expect(query('.set-dates').nativeElement.disabled).toBe(true)
  })

  it('closes and reports the result', () => {
    load()
    jest.spyOn(service, 'setFilenameDates').mockReturnValue(of({ count: 1 }))
    const close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    query('.set-dates').nativeElement.click()
    expect(close).toHaveBeenCalledWith(1)
    expect(info).toHaveBeenCalledWith('Documents with a corrected date: 1')
  })

  it('reports errors', () => {
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    jest
      .spyOn(service, 'previewFilenameDates')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.load({ documents: [1] })
    fixture.detectChanges()
    expect(query('.preview-failed')).not.toBeNull()
    load()
    jest
      .spyOn(service, 'setFilenameDates')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.start()
    expect(fixture.componentInstance.busy()).toBe(false)
    expect(error).toHaveBeenCalledTimes(2)
  })
})
