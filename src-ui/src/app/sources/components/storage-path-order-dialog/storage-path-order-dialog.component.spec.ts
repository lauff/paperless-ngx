import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { NgbActiveModal, NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { PermissionsService } from 'src/app/services/permissions.service'
import { ToastService } from 'src/app/services/toast.service'
import { SourcesService } from '../../services/sources.service'
import { StoragePathRulesService } from '../../services/storage-path-rules.service'
import { StoragePathOrderButtonComponent } from '../storage-path-order-button/storage-path-order-button.component'
import { StoragePathOrderDialogComponent } from './storage-path-order-dialog.component'

const target = (id: number, name: string, position: number, rule: object) => ({
  id,
  name,
  rule: {
    enabled: true,
    position,
    assignment: 'always',
    filter: { tags: { any: [1] } },
    ...rule,
  },
})

describe('StoragePathOrderDialogComponent', () => {
  let fixture: ComponentFixture<StoragePathOrderDialogComponent>
  let service: SourcesService
  let close: jest.Mock

  const all = (css: string) =>
    [...fixture.nativeElement.querySelectorAll(css)] as HTMLElement[]
  const texts = (css: string) => all(css).map((e) => e.textContent.trim())
  const save = () => all('.save-order')[0] as HTMLButtonElement

  beforeEach(() => {
    close = jest.fn()
    TestBed.configureTestingModule({
      imports: [StoragePathOrderDialogComponent],
      providers: [
        { provide: NgbActiveModal, useValue: { close, dismiss: jest.fn() } },
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    jest.spyOn(service, 'storagePathTargets').mockReturnValue(
      of({
        storage_paths: [
          target(1, 'Rest', 2, { filter: {} }),
          target(2, 'Taxes', 0, {}),
          target(3, 'Off', 3, { enabled: false }),
          target(4, 'Bills', 1, { assignment: 'learned', filter: {} }),
          { id: 9, name: 'no access' },
        ],
        drives: [],
      } as any)
    )
  })

  function create() {
    fixture = TestBed.createComponent(StoragePathOrderDialogComponent)
    fixture.detectChanges()
  }

  it('changes the order and offers to check the documents', () => {
    const order = jest
      .spyOn(service, 'orderStoragePaths')
      .mockReturnValueOnce(throwError(() => new Error('no')))
      .mockReturnValueOnce(of(null))
    const error = jest.spyOn(TestBed.inject(ToastService), 'showError')
    const offer = jest.spyOn(
      TestBed.inject(StoragePathRulesService),
      'offerCheck'
    )
    create()
    expect(texts('.entry-name')).toEqual(['Taxes', 'Bills', 'Rest', 'Off'])
    expect(texts('.entry-rule')).toEqual([
      'Always: Has any tag',
      'Learned',
      'Always',
      'Not automatically',
    ])
    expect(all('.entry-unreachable')).toHaveLength(0)
    expect(save().disabled).toBe(true)

    all('.move-up')[2].click()
    fixture.detectChanges()
    expect(texts('.entry-name')).toEqual(['Taxes', 'Rest', 'Bills', 'Off'])
    expect(all('.entry-unreachable')).toHaveLength(1)
    all('.move-down')[1].click()
    fixture.componentInstance.drop({ previousIndex: 1, currentIndex: 1 } as any)
    fixture.componentInstance.drop({ previousIndex: 1, currentIndex: 0 } as any)
    fixture.detectChanges()
    expect(texts('.entry-name')).toEqual(['Bills', 'Taxes', 'Rest', 'Off'])

    save().click()
    expect(error).toHaveBeenCalled()
    expect(close).not.toHaveBeenCalled()
    fixture.detectChanges()
    save().click()
    expect(order).toHaveBeenLastCalledWith([4, 2, 1, 3])
    expect(close).toHaveBeenCalled()
    expect(offer).toHaveBeenCalled()
  })

  it('says if the storage paths cannot be loaded', () => {
    jest
      .spyOn(service, 'storagePathTargets')
      .mockReturnValue(throwError(() => new Error('no')))
    create()
    expect(all('.load-failed')).toHaveLength(1)
  })

  it.each([true, false])(
    'is opened by a button (permitted: %s)',
    (permitted) => {
      jest
        .spyOn(TestBed.inject(PermissionsService), 'currentUserCan')
        .mockReturnValue(permitted)
      const open = jest
        .spyOn(TestBed.inject(NgbModal), 'open')
        .mockReturnValue(null)
      const button = TestBed.createComponent(StoragePathOrderButtonComponent)
      button.detectChanges()
      button.nativeElement.querySelector('.storage-path-order')?.click()
      expect(open).toHaveBeenCalledTimes(permitted ? 1 : 0)
    }
  )
})
