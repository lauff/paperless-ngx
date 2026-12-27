import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { FoundPhoto, PhotoSearch } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import {
  PHOTOS_PAGE_SIZE,
  PHOTO_SEARCH_REFRESH_MS,
  PhotoSearchDialogComponent,
} from './photo-search-dialog.component'

const idle: PhotoSearch = {
  running: false,
  checked: 0,
  remaining: 0,
  failed: 0,
  waiting: [],
  started_at: null,
  finished_at: null,
  found: { photo: 3, text: 1, other: 0 },
}

const photo = (document: number): FoundPhoto => ({
  document,
  title: `IMG_${document}`,
  drive_name: 'Family',
  path: `Pictures/IMG_${document}.jpg`,
  words: 0,
})

describe('PhotoSearchDialogComponent', () => {
  let fixture: ComponentFixture<PhotoSearchDialogComponent>
  let service: SourcesService
  let toasts: ToastService
  let state: jest.SpyInstance
  let found: jest.SpyInstance

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const all = (css: string) => fixture.debugElement.queryAll(By.css(css))
  const text = (css: string) => query(css)?.nativeElement.textContent.trim()
  const click = (css: string) => {
    query(css).nativeElement.click()
    fixture.detectChanges()
  }
  const clickPhoto = (index: number) => {
    all('.select-photo')[index].nativeElement.click()
    fixture.detectChanges()
  }
  const tick = () => {
    jest.advanceTimersByTime(PHOTO_SEARCH_REFRESH_MS)
    fixture.detectChanges()
  }

  function create(
    search: Partial<PhotoSearch> = {},
    photos: FoundPhoto[] = [1, 2, 3].map(photo),
    count = photos.length
  ) {
    state.mockReturnValue(of({ ...idle, ...search }))
    found.mockReturnValue(of({ count, results: photos }))
    fixture = TestBed.createComponent(PhotoSearchDialogComponent)
    fixture.detectChanges()
  }

  beforeEach(() => {
    jest.useFakeTimers()
    TestBed.configureTestingModule({
      imports: [PhotoSearchDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    toasts = TestBed.inject(ToastService)
    state = jest.spyOn(service, 'photoSearch')
    found = jest.spyOn(service, 'foundPhotos')
  })

  afterEach(() => {
    fixture.destroy()
    jest.useRealTimers()
  })

  it('starts and stops the search', () => {
    create()
    const start = jest
      .spyOn(service, 'startPhotoSearch')
      .mockReturnValue(of({ ...idle, running: true, checked: 5, remaining: 7 }))
    const stop = jest
      .spyOn(service, 'stopPhotoSearch')
      .mockReturnValue(of({ ...idle, checked: 5, finished_at: '2026-12-26' }))
    click('.start-search')
    expect(start).toHaveBeenCalled()
    expect(text('.search-running')).toContain('checked: 5, still to check: 7')
    click('.stop-search')
    expect(stop).toHaveBeenCalled()
    expect(text('.search-finished')).toContain('checked: 5')
  })

  it('reports that the search could not be started', () => {
    create()
    const error = jest.spyOn(toasts, 'showError')
    jest
      .spyOn(service, 'startPhotoSearch')
      .mockReturnValue(throwError(() => new Error()))
    click('.start-search')
    expect(error).toHaveBeenCalled()
    expect(query('.start-search').nativeElement.disabled).toBe(false)
  })

  it('names waiting sources and unreadable images', () => {
    create({ running: true, waiting: ['A', 'B'], failed: 4 })
    expect(text('.search-waiting')).toContain('A, B')
    expect(text('.search-unreadable')).toContain('4')
  })

  it('shows the first results of a running search by itself', () => {
    create({ running: true, found: { photo: 0, text: 0, other: 0 } }, [])
    expect(query('.no-photos')).not.toBeNull()
    state.mockReturnValue(of({ ...idle, running: true }))
    found.mockReturnValue(of({ count: 3, results: [1, 2, 3].map(photo) }))
    tick()
    expect(all('.found-photo')).toHaveLength(3)
  })

  it('offers further results without touching the selection', () => {
    create({ running: true })
    clickPhoto(0)
    expect(query('.load-new')).toBeNull()
    state.mockReturnValue(
      of({ ...idle, running: true, found: { photo: 4, text: 0, other: 0 } })
    )
    tick()
    expect(all('.found-photo')).toHaveLength(3)
    found.mockReturnValue(of({ count: 4, results: [1, 2, 3, 4].map(photo) }))
    click('.load-new')
    expect(all('.found-photo')).toHaveLength(4)
    expect(text('.decide')).toContain('(3)')
  })

  it('selects photos without text only', () => {
    create()
    expect(text('.decide')).toContain('(3)')
    found.mockReturnValue(of({ count: 1, results: [photo(9)] }))
    click('.group-text')
    expect(found).toHaveBeenLastCalledWith('text')
    expect(text('.decide')).toContain('(0)')
    expect(query('.keep-others').nativeElement.checked).toBe(false)
    expect(query('.decide').nativeElement.disabled).toBe(true)
    click('.keep-others')
    expect(query('.decide').nativeElement.disabled).toBe(false)
    click('.select-all')
    expect(text('.decide')).toContain('(1)')
    click('.select-none')
    expect(text('.decide')).toContain('(0)')
  })

  it('ignores the selected photos and keeps the others', () => {
    create()
    const decide = jest
      .spyOn(service, 'decideOnPhotos')
      .mockReturnValue(of({ ignored: 2, kept: 1 }))
    const info = jest.spyOn(toasts, 'showInfo')
    clickPhoto(1)
    click('.decide')
    expect(decide).toHaveBeenCalledWith([1, 3], [2])
    expect(info.mock.calls[0][0]).toContain('2')
    // Still reported by the server, whose background task is not done yet
    expect(all('.found-photo')).toHaveLength(0)
  })

  it('leaves the others alone if wanted', () => {
    create()
    const decide = jest
      .spyOn(service, 'decideOnPhotos')
      .mockReturnValue(throwError(() => new Error()))
    const error = jest.spyOn(toasts, 'showError')
    clickPhoto(1)
    click('.keep-others')
    click('.decide')
    expect(decide).toHaveBeenCalledWith([1, 3], [])
    expect(error).toHaveBeenCalled()
    expect(all('.found-photo')).toHaveLength(3)
  })

  it('shows many photos in steps and says so', () => {
    const many = Array.from({ length: PHOTOS_PAGE_SIZE + 5 }, (_, i) =>
      photo(i + 1)
    )
    create({}, many, 6000)
    expect(all('.found-photo')).toHaveLength(PHOTOS_PAGE_SIZE)
    expect(text('.not-shown')).toContain(': 5')
    expect(text('.more-later')).toContain('6000')
    click('.more-photos')
    expect(all('.found-photo')).toHaveLength(PHOTOS_PAGE_SIZE + 5)
    expect(query('.not-shown')).toBeNull()
  })

  it('says when results could not be loaded', () => {
    state.mockReturnValue(throwError(() => new Error()))
    found.mockReturnValue(throwError(() => new Error()))
    fixture = TestBed.createComponent(PhotoSearchDialogComponent)
    fixture.detectChanges()
    expect(query('.search-failed')).not.toBeNull()
  })
})
