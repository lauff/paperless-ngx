import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { EventEmitter } from '@angular/core'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { provideRouter } from '@angular/router'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { FileChange, FileChangeSummary } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  FILE_CHANGES_PAGE_SIZE,
  FileChangesComponent,
} from './file-changes.component'

const move: FileChange = {
  document: 7,
  title: 'Bill',
  kind: 'move',
  cause: 'change',
  status: 'confirm',
  drive: 3,
  drive_name: 'Business',
  old_drive_name: 'Business',
  old_path: '/Inbox/scan.pdf',
  new_path: '/Bills/Bill.pdf',
  identical_file: null,
}
const upload: FileChange = {
  ...move,
  document: 8,
  kind: 'upload',
  old_drive_name: null,
  old_path: '',
  identical_file: '/Bills/first.pdf',
}

const transfer: FileChange = {
  ...move,
  document: 9,
  kind: 'transfer',
  drive_name: 'Private',
}
const store: FileChange = { ...move, document: 10, kind: 'store' }

describe('FileChangesComponent', () => {
  let fixture: ComponentFixture<FileChangesComponent>
  let service: SourcesService

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const text = (css: string): string | undefined =>
    query(css)?.nativeElement.textContent.trim()
  const click = (css: string) => {
    query(css).nativeElement.click()
    fixture.detectChanges()
  }

  function create(
    summary: Partial<FileChangeSummary> = {},
    results: FileChange[] = [move, upload]
  ) {
    jest
      .spyOn(service, 'fileChangeSummary')
      .mockReturnValue(
        of({ waiting: 60, collected: 0, merges: 0, limit: 50, ...summary })
      )
    jest
      .spyOn(service, 'listFileChanges')
      .mockReturnValue(of({ count: 60, results } as any))
    fixture = TestBed.createComponent(FileChangesComponent)
    fixture.detectChanges()
  }

  /** Answers the confirmation dialog. */
  function dialog(): any {
    const instance = { confirmClicked: new EventEmitter<void>() }
    jest.spyOn(TestBed.inject(NgbModal), 'open').mockReturnValue({
      componentInstance: instance,
      close: jest.fn(),
    } as unknown as NgbModalRef)
    return instance
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [FileChangesComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
        provideRouter([]),
      ],
    })
    service = TestBed.inject(SourcesService)
  })

  it('renders nothing if there is nothing to decide', () => {
    create({ waiting: 0 })
    expect(query('.file-changes')).toBeNull()
  })

  it('renders nothing if the summary is not available', () => {
    create()
    jest
      .spyOn(service, 'fileChangeSummary')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    fixture.componentInstance.reload()
    fixture.detectChanges()
    expect(query('.file-changes')).toBeNull()
  })

  it('explains what is waiting', () => {
    create({ merges: 2 })
    expect(text('.changes-count')).toBe('60')
    expect(text('.changes-waiting')).toContain('More than 50 files')
    expect(text('.changes-merges')).toContain('2')
    expect(query('.changes-collected')).toBeNull()
    expect(query('.file-change')).toBeNull()
  })

  it('explains what was collected while indexing', () => {
    create({ waiting: 0, collected: 3 })
    expect(text('.changes-collected')).toContain('once all files')
    expect(query('.changes-waiting')).toBeNull()
  })

  it('lists old and new paths page by page', () => {
    create()
    click('.toggle-changes')
    expect(service.listFileChanges).toHaveBeenLastCalledWith(
      1,
      FILE_CHANGES_PAGE_SIZE
    )
    const rows = fixture.debugElement.queryAll(By.css('.file-change'))
    expect(rows).toHaveLength(2)
    expect(rows[0].nativeElement.textContent).toContain('/Inbox/scan.pdf')
    expect(rows[0].nativeElement.textContent).toContain('/Bills/Bill.pdf')
    expect(rows[0].query(By.css('.identical-file'))).toBeNull()
    expect(rows[1].nativeElement.textContent).toContain('Stored in Paperless')
    expect(rows[1].nativeElement.textContent).toContain('/Bills/first.pdf')
    expect(text('.changes-page')).toBe('1 / 3')
    click('.changes-next')
    expect(service.listFileChanges).toHaveBeenLastCalledWith(2, 25)
    click('.changes-prev')
    expect(service.listFileChanges).toHaveBeenLastCalledWith(1, 25)
    click('.toggle-changes')
    expect(query('.file-change')).toBeNull()
  })

  it('names the new place if a file leaves its source', () => {
    create({}, [move, transfer, store])
    click('.toggle-changes')
    const rows = fixture.debugElement.queryAll(By.css('.file-change'))
    const places = rows.map((row) =>
      ['.change-source', '.new-place'].map((css) =>
        row.query(By.css(css))?.nativeElement.textContent.trim()
      )
    )
    expect(places).toEqual([
      ['Business', undefined],
      ['Business', 'Private'],
      ['Business', 'Paperless'],
    ])
  })

  it('decides single files and reloads', () => {
    create()
    click('.toggle-changes')
    const confirm = jest
      .spyOn(service, 'confirmFileChanges')
      .mockReturnValue(of({ count: 1 }))
    const reject = jest
      .spyOn(service, 'rejectFileChanges')
      .mockReturnValue(of({ count: 1 }))
    click('.confirm-change')
    expect(confirm).toHaveBeenCalledWith({ documents: [7] })
    click('.reject-change')
    expect(reject).toHaveBeenCalledWith({ documents: [7] })
    expect(service.fileChangeSummary).toHaveBeenCalledTimes(3)
    expect(service.listFileChanges).toHaveBeenCalledTimes(3)
    expect(fixture.componentInstance.busy()).toBe(false)
  })

  it.each([
    ['.confirm-all', 'confirmFileChanges'],
    ['.reject-all', 'rejectFileChanges'],
  ] as const)('%s asks before deciding everything', (button, method) => {
    create()
    const decide = jest
      .spyOn(service, method)
      .mockReturnValue(of({ count: 60 }))
    const instance = dialog()
    click(button)
    expect(decide).not.toHaveBeenCalled()
    expect(instance.messageBold).toContain('60')
    instance.confirmClicked.emit()
    expect(decide).toHaveBeenCalledWith({ all: true })
  })

  it('reports errors', () => {
    create()
    const failure = throwError(() => ({ status: 500 }))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    jest.spyOn(service, 'listFileChanges').mockReturnValue(failure)
    click('.toggle-changes')
    jest.spyOn(service, 'confirmFileChanges').mockReturnValue(failure)
    fixture.componentInstance.confirm({ all: true })
    jest.spyOn(service, 'rejectFileChanges').mockReturnValue(failure)
    fixture.componentInstance.reject({ all: true })
    expect(error).toHaveBeenCalledTimes(3)
    expect(fixture.componentInstance.busy()).toBe(false)
  })
})
