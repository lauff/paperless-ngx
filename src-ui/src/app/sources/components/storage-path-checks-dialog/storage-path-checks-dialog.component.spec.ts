import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { NgbActiveModal, NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { ToastService } from 'src/app/services/toast.service'
import { StoragePathCheckPlan } from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'
import { StoragePathRulesService } from '../../services/storage-path-rules.service'
import {
  CHECKS_PAGE_SIZE,
  StoragePathChecksDialogComponent,
} from './storage-path-checks-dialog.component'

const change = (document: number, values = {}) => ({
  document,
  title: `Document ${document}`,
  old_name: null,
  new_name: 'Taxes',
  assigned_by: 'always' as const,
  waiting: false,
  ...values,
})

const plan = (values: Partial<StoragePathCheckPlan>): StoragePathCheckPlan => ({
  changes: [],
  set_automatic: [],
  fixed: 0,
  unchanged: 0,
  not_permitted: 0,
  ...values,
})

describe('StoragePathChecksDialogComponent', () => {
  let fixture: ComponentFixture<StoragePathChecksDialogComponent>
  let service: SourcesService
  let preview: jest.SpyInstance
  let close: jest.Mock

  const all = (css: string) =>
    [...fixture.nativeElement.querySelectorAll(css)] as HTMLElement[]
  const start = () => all('.start-checks')[0] as HTMLButtonElement

  beforeEach(() => {
    close = jest.fn()
    TestBed.configureTestingModule({
      imports: [StoragePathChecksDialogComponent],
      providers: [
        { provide: NgbActiveModal, useValue: { close, dismiss: jest.fn() } },
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    preview = jest.spyOn(service, 'previewStoragePathChecks')
  })

  function create(answer: StoragePathCheckPlan, includeFixed = false) {
    preview.mockReturnValue(of(answer))
    fixture = TestBed.createComponent(StoragePathChecksDialogComponent)
    fixture.componentInstance.load({ all: true, filters: {} }, includeFixed)
    fixture.detectChanges()
  }

  it('lists the changes and starts with exactly these documents', () => {
    create(
      plan({
        changes: [
          change(1),
          change(2, {
            old_name: 'Bills',
            assigned_by: 'learned',
            waiting: true,
          }),
        ],
        fixed: 4,
        unchanged: 5,
        not_permitted: 6,
      })
    )
    expect(all('.path-change')).toHaveLength(2)
    expect(all('.paths')[0].textContent).toContain('No storage path')
    expect(all('.paths')[1].textContent).toMatch(/Bills\s+→ Taxes\s+Learned/)
    expect(all('.checks-waiting')[0].textContent).toContain('1')
    expect(all('.stay-fixed')[0].textContent).toContain('4')
    expect(all('.unchanged')[0].textContent).toContain('5')
    expect(all('.not-permitted')[0].textContent).toContain('6')

    preview.mockReturnValue(
      of(plan({ changes: [change(1)], set_automatic: [1, 3] }))
    )
    const box = all('.include-fixed')[0] as HTMLInputElement
    box.checked = true
    box.dispatchEvent(new Event('change'))
    fixture.detectChanges()
    expect(preview).toHaveBeenLastCalledWith({ all: true, filters: {} }, true)
    expect(all('.set-automatic')[0].textContent).toContain('2')

    const check = jest
      .spyOn(service, 'checkStoragePaths')
      .mockReturnValueOnce(throwError(() => new Error('no')))
      .mockReturnValueOnce(of({ count: 2 }))
    const toasts = TestBed.inject(ToastService)
    const failed = jest.spyOn(toasts, 'showError')
    start().click()
    expect(failed).toHaveBeenCalled()
    fixture.detectChanges()
    start().click()
    expect(check).toHaveBeenLastCalledWith([1, 3], true)
    expect(close).toHaveBeenCalledWith(2)
  })

  it('shows more on request, or that there is nothing to do', () => {
    create(
      plan({
        changes: Array.from({ length: CHECKS_PAGE_SIZE + 1 }, (_, i) =>
          change(i + 1)
        ),
      })
    )
    expect(all('.path-change')).toHaveLength(CHECKS_PAGE_SIZE)
    all('.more-changes')[0].click()
    fixture.detectChanges()
    expect(all('.path-change')).toHaveLength(CHECKS_PAGE_SIZE + 1)

    create(plan({ unchanged: 3 }), true)
    expect(all('.no-changes')).toHaveLength(1)
    expect(start().disabled).toBe(true)
  })

  it('shows why there is no preview', () => {
    preview.mockReturnValue(
      throwError(() => ({ error: { documents: 'Too many' } }))
    )
    fixture = TestBed.createComponent(StoragePathChecksDialogComponent)
    fixture.detectChanges()
    expect(all('.spinner-border')).toHaveLength(1)
    fixture.componentInstance.load({ documents: [1] }, false)
    fixture.detectChanges()
    expect(all('.preview-failed')[0].textContent).toBe('Too many')
    expect(start().disabled).toBe(true)
  })

  it('is offered after the rules changed', () => {
    const load = jest.fn()
    jest
      .spyOn(TestBed.inject(NgbModal), 'open')
      .mockReturnValue({ componentInstance: { load } } as any)
    const show = jest.spyOn(TestBed.inject(ToastService), 'show')
    TestBed.inject(StoragePathRulesService).offerCheck()
    show.mock.calls[0][0].action()
    expect(load).toHaveBeenCalledWith({ all: true, filters: {} }, false)
  })
})
