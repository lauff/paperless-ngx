import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { ProblemFile, ProblemGroup } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  PROBLEMS_PAGE_SIZE,
  ProblemsDialogComponent,
} from './problems-dialog.component'

const groups: ProblemGroup[] = [
  { cause: 'unsupported_type', count: 41, ignorable: 40 },
  { cause: 'damaged', count: 2, ignorable: 2 },
  { cause: 'processing_failed', count: 1, ignorable: 0 },
]

const file = (id: number, ignorable = true): ProblemFile => ({
  id,
  path: `/f${id}.xlsx`,
  cause: 'unsupported_type',
  last_error: `f${id}.xlsx: Unsupported mime type text/html`,
  attempts: 3,
  finished_at: null,
  ignorable,
})

describe('ProblemsDialogComponent', () => {
  let fixture: ComponentFixture<ProblemsDialogComponent>
  let component: ProblemsDialogComponent
  let service: SourcesService
  let toast: ToastService
  let loadGroups: jest.SpyInstance
  let loadFiles: jest.SpyInstance

  const all = (css: string) => fixture.debugElement.queryAll(By.css(css))
  const text = (css: string) =>
    all(css).map((e) => e.nativeElement.textContent.trim())
  const click = (css: string, index = 0) => {
    all(css)[index].nativeElement.click()
    fixture.detectChanges()
  }

  function create(result: ProblemGroup[] = groups) {
    loadGroups = jest
      .spyOn(service, 'problemGroups')
      .mockReturnValue(of(result))
    fixture = TestBed.createComponent(ProblemsDialogComponent)
    component = fixture.componentInstance
    component.drive.set({
      id: 4,
      account: 1,
      kind: 'local',
      external_id: '/mnt/x',
      root_path: '/',
      name: 'Main',
    })
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [ProblemsDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    loadFiles = jest.spyOn(service, 'listProblems').mockReturnValue(
      of({
        count: 41,
        next: null,
        previous: null,
        results: [file(1), file(2, false)],
      })
    )
  })

  it('shows the groups and loads files only when one is opened', () => {
    create()
    expect(text('.group-count')).toEqual(['41', '2', '1'])
    expect(text('.problem-group')[0]).toContain('File type not supported')
    expect(text('.retry-all')[0]).toContain('44')
    expect(loadFiles).not.toHaveBeenCalled()
    click('.toggle-group')
    expect(loadFiles).toHaveBeenCalledWith(
      4,
      'unsupported_type',
      1,
      PROBLEMS_PAGE_SIZE
    )
    expect(text('.problem-path')).toEqual(['/f1.xlsx', '/f2.xlsx'])
    expect(text('.problem-error')[0]).toBe(
      'f1.xlsx: Unsupported mime type text/html'
    )
    click('.toggle-group')
    expect(all('.problem-file')).toHaveLength(0)
  })

  it('opens the only group at once', () => {
    create([groups[1]])
    expect(component.openCause()).toBe('damaged')
    expect(all('.problems-next')).toHaveLength(0)
  })

  it('pages through a group and starts another one at page 1', () => {
    create()
    click('.toggle-group')
    expect(text('.problems-page')).toEqual(['1 / 2'])
    click('.problems-next')
    expect(loadFiles).toHaveBeenLastCalledWith(4, 'unsupported_type', 2, 25)
    expect(all('.problems-next')[0].nativeElement.disabled).toBe(true)
    click('.problems-prev')
    expect(loadFiles).toHaveBeenLastCalledWith(4, 'unsupported_type', 1, 25)
    click('.problems-next')
    click('.toggle-group', 1)
    expect(loadFiles).toHaveBeenLastCalledWith(4, 'damaged', 1, 25)
  })

  it('retries a file, a group and everything', () => {
    create()
    const retry = jest
      .spyOn(service, 'retryProblems')
      .mockReturnValue(of({ queued: 1 }))
    const retryFailed = jest
      .spyOn(service, 'retryFailed')
      .mockReturnValue(of({ queued: 44 }))
    const info = jest.spyOn(toast, 'showInfo')
    click('.toggle-group')
    click('.retry-file')
    expect(retry).toHaveBeenLastCalledWith(4, { ids: [1] })
    expect(loadGroups).toHaveBeenCalledTimes(2)
    click('.retry-group', 1)
    expect(retry).toHaveBeenLastCalledWith(4, { cause: 'damaged' })
    click('.retry-all')
    expect(retryFailed).toHaveBeenCalledWith(4)
    expect(info).toHaveBeenLastCalledWith('Queued again: 44')
  })

  it('ignores a file, but not a new version of an indexed one', () => {
    create()
    const ignore = jest
      .spyOn(service, 'ignoreProblems')
      .mockReturnValue(of({ ignored: 1 }))
    click('.toggle-group')
    expect(all('.ignore-file')).toHaveLength(1)
    expect(all('.problem-version')).toHaveLength(1)
    click('.ignore-file')
    expect(ignore).toHaveBeenCalledWith(4, { ids: [1] })
  })

  it('asks before ignoring a group', () => {
    create()
    const ignore = jest
      .spyOn(service, 'ignoreProblems')
      .mockReturnValue(of({ ignored: 40 }))
    // nothing to ignore in the last group
    expect(all('.ignore-group')).toHaveLength(2)
    click('.ignore-group')
    expect(ignore).not.toHaveBeenCalled()
    expect(text('.confirm-question')).toEqual(['Ignore all (40)?'])
    click('.cancel-ignore')
    expect(all('.confirm-ignore')).toHaveLength(0)
    click('.ignore-group')
    click('.confirm-ignore')
    expect(ignore).toHaveBeenCalledWith(4, { cause: 'unsupported_type' })
    expect(all('.confirm-ignore')).toHaveLength(0)
  })

  it('goes back a page or closes the group when it shrinks', () => {
    create()
    jest.spyOn(service, 'ignoreProblems').mockReturnValue(of({ ignored: 1 }))
    click('.toggle-group')
    click('.problems-next')
    loadGroups.mockReturnValue(of([{ ...groups[0], count: 25 }, groups[1]]))
    click('.ignore-file')
    expect(loadFiles).toHaveBeenLastCalledWith(4, 'unsupported_type', 1, 25)
    loadGroups.mockReturnValue(of([]))
    click('.ignore-file')
    expect(component.openCause()).toBeNull()
    expect(all('.no-problems')).toHaveLength(1)
    expect(all('.retry-all')).toHaveLength(0)
  })

  it('reports errors', () => {
    create()
    const error = jest.spyOn(toast, 'showError')
    const fail = () => throwError(() => new Error('500'))
    jest.spyOn(service, 'retryProblems').mockReturnValue(fail())
    jest.spyOn(service, 'ignoreProblems').mockReturnValue(fail())
    click('.retry-group')
    click('.toggle-group')
    click('.ignore-file')
    expect(error).toHaveBeenCalledTimes(2)
    expect(component.busy()).toBe(false)
    loadFiles.mockReturnValue(fail())
    click('.problems-next')
    expect(all('.problems-error')).toHaveLength(1)
  })

  it('reports that the groups could not be loaded', () => {
    jest
      .spyOn(service, 'problemGroups')
      .mockReturnValue(throwError(() => new Error('500')))
    fixture = TestBed.createComponent(ProblemsDialogComponent)
    fixture.componentInstance.drive.set({ id: 4 } as any)
    fixture.detectChanges()
    expect(all('.problems-error')).toHaveLength(1)
    expect(all('.spinner-border')).toHaveLength(0)
  })

  it('has a text for every cause', () => {
    create()
    const causes = [
      'unsupported_type',
      'password',
      'service_unavailable',
      'damaged',
      'conversion_failed',
      'interrupted',
      'source_error',
      'processing_failed',
      'other',
    ]
    expect(new Set(causes.map((c) => component.causeLabel(c))).size).toBe(9)
    causes.forEach((c) => expect(component.causeHint(c)).toBeTruthy())
    expect(component.causeLabel('from the future')).toBe('Other cause')
  })
})
