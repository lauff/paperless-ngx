import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { StoragePathTarget } from '../../data/storage-location'
import { SourcesService } from '../../services/sources.service'
import { StoragePathReviewComponent } from './storage-path-review.component'

const converted: StoragePathTarget = {
  id: 1,
  name: 'Invoices',
  path: 'Invoices/{{ title }}',
  location: 'source',
  drive: 3,
  drive_name: 'Business',
  source_removed: false,
  review: 'converted',
  original_path: 'business/Invoices/{{ title }}',
  suggested_drive: null,
  suggested_path: '',
}
const candidate: StoragePathTarget = {
  ...converted,
  id: 2,
  name: 'Taxes',
  path: 'business/Taxes/{{ title }}',
  location: 'current',
  drive: null,
  drive_name: '',
  review: 'candidate',
  original_path: '',
  suggested_drive: 3,
  suggested_path: 'Taxes/{{ title }}',
}

describe('StoragePathReviewComponent', () => {
  let fixture: ComponentFixture<StoragePathReviewComponent>
  let service: SourcesService

  const entries = () => fixture.debugElement.queryAll(By.css('.review-entry'))
  const click = (css: string) => {
    fixture.debugElement.query(By.css(css)).nativeElement.click()
    fixture.detectChanges()
  }

  function create(storage_paths: StoragePathTarget[]) {
    jest.spyOn(service, 'storagePathTargets').mockReturnValue(
      of({
        storage_paths,
        drives: [{ id: 3, name: 'Business', mode: 'read_only' as const }],
      })
    )
    fixture = TestBed.createComponent(StoragePathReviewComponent)
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [StoragePathReviewComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
  })

  it('lists converted paths and candidates until they are settled', () => {
    create([converted, candidate, { ...candidate, id: 3, review: '' }])
    expect(entries()).toHaveLength(2)
    expect(entries()[0].nativeElement.textContent).toContain(
      'business/Invoices/{{ title }}'
    )
    expect(entries()[1].nativeElement.textContent).toContain('Business')
    const update = jest
      .spyOn(service, 'updateStoragePathTarget')
      .mockImplementation((id) =>
        of({ ...(id === 1 ? converted : candidate), review: '' })
      )
    click('.review-convert')
    expect(update).toHaveBeenLastCalledWith(2, {
      path: 'Taxes/{{ title }}',
      location: 'source',
      drive: 3,
    })
    click('.review-done')
    expect(update).toHaveBeenLastCalledWith(1, {})
    expect(
      fixture.debugElement.query(By.css('.storage-path-review'))
    ).toBeNull()
  })

  it('offers no conversion if the source is gone', () => {
    create([{ ...candidate, suggested_drive: null, suggested_path: '' }])
    expect(fixture.debugElement.query(By.css('.review-convert'))).toBeNull()
    expect(fixture.componentInstance.driveName(99)).toBe('')
  })

  it('reports errors and keeps the entry', () => {
    create([candidate])
    jest
      .spyOn(service, 'updateStoragePathTarget')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    click('.review-keep')
    expect(error).toHaveBeenCalled()
    expect(entries()).toHaveLength(1)
  })

  it('renders nothing on errors', () => {
    jest
      .spyOn(service, 'storagePathTargets')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    fixture = TestBed.createComponent(StoragePathReviewComponent)
    fixture.detectChanges()
    expect(entries()).toHaveLength(0)
  })
})
