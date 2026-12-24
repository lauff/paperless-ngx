import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { PlannedMove, StorageMovePlan } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  MOVES_PAGE_SIZE,
  StorageMovesDialogComponent,
} from './storage-moves-dialog.component'

const move: PlannedMove = {
  document: 1,
  title: 'Bill',
  kind: 'move',
  drive_name: 'Business',
  old_drive_name: 'Business',
  old_path: '/scan.pdf',
  new_path: '/Bills/Bill.pdf',
  waiting: false,
  identical_file: null,
}
const plan: StorageMovePlan = {
  moves: [move],
  refused: [],
  in_place: 0,
  needs_confirmation: false,
}

describe('StorageMovesDialogComponent', () => {
  let fixture: ComponentFixture<StorageMovesDialogComponent>
  let service: SourcesService

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const all = (css: string) => fixture.debugElement.queryAll(By.css(css))
  const text = (css: string) => query(css)?.nativeElement.textContent.trim()

  function load(changes: Partial<StorageMovePlan> = {}) {
    jest
      .spyOn(service, 'previewStorageMoves')
      .mockReturnValue(of({ ...plan, ...changes }))
    fixture.componentInstance.load({ documents: [1, 2] })
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [StorageMovesDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    fixture = TestBed.createComponent(StorageMovesDialogComponent)
    fixture.detectChanges()
  })

  it('waits for the preview', () => {
    expect(query('.spinner-border')).not.toBeNull()
    expect(query('.start-moves').nativeElement.disabled).toBe(true)
  })

  it('shows old and new paths, identical files and reasons', () => {
    load({
      moves: [
        move,
        {
          ...move,
          document: 2,
          old_drive_name: null,
          old_path: '',
          identical_file: '/Bills/same.pdf',
        },
        { ...move, document: 3, drive_name: null, waiting: true },
      ],
      refused: [
        { document: 4, title: 'X', path: '/x.pdf', reason: 'No storage path' },
      ],
      in_place: 7,
      needs_confirmation: true,
    })
    expect(text('.moves-count')).toContain('moved: 3.')
    expect(text('.moves-merges')).toContain('folder: 1.')
    expect(query('.moves-confirm')).not.toBeNull()
    const rows = all('.planned-move').map((r) => r.nativeElement.textContent)
    expect(rows[0]).toContain('/scan.pdf')
    expect(rows[0]).toContain('Business: /Bills/Bill.pdf')
    expect(rows[1]).toContain('Stored in Paperless so far')
    expect(rows[1]).toContain('/Bills/same.pdf')
    expect(rows[2]).toContain('→ Paperless:')
    expect(rows[2]).toContain('no inbox tag')
    expect(text('.in-place')).toContain('7')
    expect(text('.refused-file .reason')).toBe('No storage path')
  })

  it('shows long lists step by step', () => {
    const many = Array.from({ length: MOVES_PAGE_SIZE + 5 }, (_, i) => i)
    load({
      moves: many.map((document) => ({ ...move, document })),
      refused: many.map((document) => ({
        document,
        title: '',
        path: '',
        reason: '',
      })),
    })
    expect(all('.planned-move')).toHaveLength(MOVES_PAGE_SIZE)
    query('.more-moves').nativeElement.click()
    query('.more-refused').nativeElement.click()
    fixture.detectChanges()
    expect(all('.planned-move')).toHaveLength(many.length)
    expect(all('.refused-file')).toHaveLength(many.length)
    expect(query('.more-moves')).toBeNull()
  })

  it('moves exactly the previewed files', () => {
    load()
    const start = jest
      .spyOn(service, 'moveToStoragePath')
      .mockReturnValue(of({ count: 1, needs_confirmation: false }))
    const close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
    const info = jest.spyOn(TestBed.inject(ToastService), 'showInfo')
    query('.start-moves').nativeElement.click()
    expect(start).toHaveBeenCalledWith([1])
    expect(close).toHaveBeenCalledWith(1)
    expect(info).toHaveBeenCalledWith('Files that are being moved: 1')
    start.mockReturnValue(of({ count: 1, needs_confirmation: true }))
    fixture.componentInstance.start()
    expect(info).toHaveBeenLastCalledWith(
      expect.stringContaining('administrator')
    )
  })

  it('has nothing to start if nothing moves', () => {
    load({ moves: [] })
    expect(query('.no-moves')).not.toBeNull()
    expect(query('.start-moves').nativeElement.disabled).toBe(true)
  })

  it('reports errors', () => {
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    jest
      .spyOn(service, 'previewStorageMoves')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.load({ documents: [1] })
    fixture.detectChanges()
    expect(query('.preview-failed')).not.toBeNull()
    load()
    jest
      .spyOn(service, 'moveToStoragePath')
      .mockReturnValue(throwError(() => new Error('no')))
    fixture.componentInstance.start()
    expect(fixture.componentInstance.busy()).toBe(false)
    expect(error).toHaveBeenCalledTimes(2)
  })
})
