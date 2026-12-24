import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { EventEmitter } from '@angular/core'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbModal, NgbModalRef } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { FileDeletion } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  FILE_DELETIONS_PAGE_SIZE,
  FileDeletionsComponent,
} from './file-deletions.component'

const waiting: FileDeletion = {
  document: 7,
  title: 'Bill',
  drive: 3,
  drive_name: 'Server',
  path: '/Bills/bill.pdf',
  status: 'confirm',
  place: 'source',
  wanted: 'deleted',
  removes_to: 'gone',
  error: '',
  created: '2026-12-24T12:00:00Z',
}
const changed: FileDeletion = {
  ...waiting,
  document: 8,
  status: 'failed',
  error: 'The file was changed',
}
const restoring: FileDeletion = {
  ...changed,
  document: 9,
  place: 'trash_folder',
  wanted: 'restored',
}

describe('FileDeletionsComponent', () => {
  let fixture: ComponentFixture<FileDeletionsComponent>
  let service: SourcesService
  let summary: jest.SpyInstance
  let list: jest.SpyInstance
  let decide: jest.SpyInstance

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const click = (css: string) => {
    query(css).nativeElement.click()
    fixture.detectChanges()
  }

  function create(waitingCount: number, failed: number) {
    summary.mockReturnValue(of({ waiting: waitingCount, failed, limit: 50 }))
    fixture = TestBed.createComponent(FileDeletionsComponent)
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [FileDeletionsComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    summary = jest.spyOn(service, 'fileDeletionSummary')
    list = jest.spyOn(service, 'listFileDeletions').mockImplementation(
      (status) =>
        of({
          results: status === 'confirm' ? [waiting] : [changed, restoring],
        }) as any
    )
    decide = jest
      .spyOn(service, 'decideFileDeletions')
      .mockReturnValue(of({ count: 1 }))
  })

  it('renders nothing if there is nothing to decide', () => {
    create(0, 0)
    expect(query('.file-deletions')).toBeNull()
    summary.mockReturnValue(throwError(() => ({ status: 403 })))
    fixture.componentInstance.reload()
    fixture.detectChanges()
    expect(query('.file-deletions')).toBeNull()
  })

  it('lists files that wait for a confirmation page by page', () => {
    create(60, 0)
    expect(query('.deletions-failed')).toBeNull()
    expect(query('.deletions-waiting').nativeElement.textContent).toContain(
      '60. More than 50'
    )
    click('.toggle-waiting')
    expect(list).toHaveBeenLastCalledWith(
      'confirm',
      1,
      FILE_DELETIONS_PAGE_SIZE
    )
    expect(query('.for-good')).not.toBeNull()
    expect(query('.deletions-page').nativeElement.textContent).toBe('1 / 3')
    click('.deletions-next')
    expect(list).toHaveBeenLastCalledWith(
      'confirm',
      2,
      FILE_DELETIONS_PAGE_SIZE
    )
    click('.deletions-prev')
    expect(fixture.componentInstance.page()).toBe(1)
    click('.toggle-waiting')
    expect(query('.file-deletion')).toBeNull()
  })

  it('deletes all after asking', () => {
    create(60, 0)
    const dialog: any = { confirmClicked: new EventEmitter<void>() }
    const close = jest.fn()
    jest.spyOn(TestBed.inject(NgbModal), 'open').mockReturnValue({
      componentInstance: dialog,
      close,
    } as unknown as NgbModalRef)
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    click('.delete-all')
    expect(dialog.messageBold).toBe('Delete 60 files?')
    expect(decide).not.toHaveBeenCalled()
    dialog.confirmClicked.emit()
    expect(close).toHaveBeenCalled()
    expect(decide).toHaveBeenCalledWith('confirm', { all: true })
    expect(info).toHaveBeenCalledWith('Files that are being deleted: 1')
  })

  it('decides single files and closes the list when none is left', () => {
    create(1, 0)
    click('.toggle-waiting')
    click('.keep-file')
    expect(decide).toHaveBeenLastCalledWith('reject', { documents: [7] })
    expect(list).toHaveBeenCalledTimes(2)
    summary.mockReturnValue(of({ waiting: 0, failed: 1, limit: 50 }))
    click('.delete-file')
    expect(decide).toHaveBeenLastCalledWith('confirm', { documents: [7] })
    expect(fixture.componentInstance.view()).toBeNull()
    click('.retry-all')
    expect(decide).toHaveBeenLastCalledWith('retry', { all: true })
  })

  it('shows why files failed', () => {
    create(0, 2)
    click('.toggle-failed')
    expect(query('.deletion-error').nativeElement.textContent).toBe(
      'The file was changed'
    )
    // Only a file that is still in its place can be kept there
    expect(fixture.debugElement.queryAll(By.css('.dismiss-file'))).toHaveLength(
      1
    )
    click('.dismiss-file')
    expect(decide).toHaveBeenLastCalledWith('dismiss', { documents: [8] })
    click('.retry-file')
    expect(decide).toHaveBeenLastCalledWith('retry', { documents: [8] })
  })

  it('reports errors', () => {
    create(1, 0)
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    list.mockReturnValue(throwError(() => new Error('no')))
    click('.toggle-waiting')
    decide.mockReturnValue(throwError(() => new Error('no')))
    click('.keep-all')
    expect(error).toHaveBeenCalledTimes(2)
    expect(fixture.componentInstance.busy()).toBe(false)
  })
})
