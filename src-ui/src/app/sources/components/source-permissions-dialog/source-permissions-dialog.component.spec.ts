import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { of, throwError } from 'rxjs'
import { PermissionsFormComponent } from 'src/app/components/common/input/permissions/permissions-form/permissions-form.component'
import { PermissionsService } from 'src/app/services/permissions.service'
import { GroupService } from 'src/app/services/rest/group.service'
import { UserService } from 'src/app/services/rest/user.service'
import { ToastService } from 'src/app/services/toast.service'
import { PermissionsTarget, SourcePermissions } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { SourcePermissionsDialogComponent } from './source-permissions-dialog.component'

const account: PermissionsTarget = { type: 'account', id: 1, name: 'Business' }
const drive: PermissionsTarget = { type: 'drive', id: 10, name: 'Invoices' }
const stored: SourcePermissions = {
  owner: 3,
  permissions: {
    view: { users: [4], groups: [1] },
    change: { users: [], groups: [] },
  },
  confirmed: true,
  can_change_owner: true,
  can_apply: true,
  documents: 120,
  documents_without_owner: 100,
}

describe('SourcePermissionsDialogComponent', () => {
  let fixture: ComponentFixture<SourcePermissionsDialogComponent>
  let component: SourcePermissionsDialogComponent
  let service: SourcesService
  let toast: ToastService
  let canList: jest.SpyInstance
  let close: jest.SpyInstance
  let saved: jest.Mock

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const text = () => fixture.nativeElement.textContent as string
  const form = () =>
    fixture.debugElement.query(By.directive(PermissionsFormComponent))
      ?.componentInstance as PermissionsFormComponent

  function create(
    target: PermissionsTarget,
    changes: Partial<SourcePermissions> = {}
  ) {
    jest
      .spyOn(service, 'getPermissions')
      .mockReturnValue(of({ ...stored, ...changes }))
    fixture = TestBed.createComponent(SourcePermissionsDialogComponent)
    component = fixture.componentInstance
    component.target.set(target)
    saved = jest.fn()
    component.saved.subscribe(saved)
    fixture.detectChanges()
    fixture.detectChanges()
  }

  function check(css: string, checked: boolean) {
    const box = query(css).nativeElement as HTMLInputElement
    box.checked = checked
    box.dispatchEvent(new Event('change'))
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [SourcePermissionsDialogComponent],
      providers: [
        NgbActiveModal,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
    toast = TestBed.inject(ToastService)
    close = jest.spyOn(TestBed.inject(NgbActiveModal), 'close')
    canList = jest
      .spyOn(TestBed.inject(PermissionsService), 'currentUserCan')
      .mockReturnValue(true)
    const users = [
      { id: 3, username: 'markus' },
      { id: 4, username: 'anna' },
    ]
    jest
      .spyOn(TestBed.inject(UserService), 'listAll')
      .mockReturnValue(of({ count: 2, results: users, all: [3, 4] } as any))
    jest.spyOn(TestBed.inject(GroupService), 'listAll').mockReturnValue(
      of({
        count: 1,
        results: [{ id: 1, name: 'family' }],
        all: [1],
      } as any)
    )
  })

  it('shows and saves owner, users and groups of an account', () => {
    create(account)
    expect(service.getPermissions).toHaveBeenCalledWith(account)
    expect(text()).toContain('Permissions for Business')
    expect(form().users.map((u) => u.username)).toEqual(['markus', 'anna'])
    expect(form().form.value.owner).toBe(3)
    expect(query('.inherit')).toBeNull()
    expect(query('.unconfirmed')).toBeNull()
    expect(query('.apply-counts').nativeElement.textContent).toContain('100')

    form().form.patchValue({ owner: 4 })
    const update = jest
      .spyOn(service, 'updatePermissions')
      .mockReturnValue(of(stored))
    query('.save-permissions').nativeElement.click()
    expect(update).toHaveBeenCalledWith(account, {
      owner: 4,
      set_permissions: stored.permissions,
      apply_to_documents: false,
    })
    expect(close).toHaveBeenCalled()
    expect(saved).toHaveBeenCalled()
  })

  it('saves "no owner" and applies to existing documents on request', () => {
    create(account, { confirmed: false })
    expect(query('.unconfirmed')).not.toBeNull()
    form().form.patchValue({ owner: null })
    check('.apply', true)
    const info = jest.spyOn(toast, 'showInfo')
    const update = jest
      .spyOn(service, 'updatePermissions')
      .mockReturnValue(of(stored))
    component.save()
    expect(update).toHaveBeenCalledWith(
      account,
      expect.objectContaining({ owner: null, apply_to_documents: true })
    )
    expect(info).toHaveBeenCalledWith(expect.stringContaining('background'))
  })

  it('switches a source between its own and the permissions of the account', () => {
    create(drive, { inherit: true })
    expect(query('.inherit').nativeElement.checked).toBe(true)
    expect(form()).toBeUndefined()
    const update = jest
      .spyOn(service, 'updatePermissions')
      .mockReturnValue(of(stored))
    component.save()
    expect(update).toHaveBeenLastCalledWith(drive, {
      inherit: true,
      apply_to_documents: false,
    })

    component.saving.set(false)
    check('.inherit', false)
    expect(form().form.value.owner).toBe(3)
    component.save()
    expect(update).toHaveBeenLastCalledWith(drive, {
      inherit: false,
      owner: 3,
      set_permissions: stored.permissions,
      apply_to_documents: false,
    })
  })

  it('lets owners without admin rights change everything but the owner', () => {
    create(account, { can_change_owner: false, can_apply: false })
    expect(form().form.get('owner').disabled).toBe(true)
    expect(form().form.get('set_permissions').enabled).toBe(true)
    expect(query('.owner-fixed')).not.toBeNull()
    expect(query('.apply')).toBeNull()
    form().form.patchValue({
      set_permissions: { change: { users: [4], groups: [] } },
    })
    const update = jest
      .spyOn(service, 'updatePermissions')
      .mockReturnValue(of(stored))
    component.save()
    expect(update).toHaveBeenCalledWith(account, {
      set_permissions: {
        ...stored.permissions,
        change: { users: [4], groups: [] },
      },
      apply_to_documents: false,
    })
  })

  it('explains when users and groups may not be listed', () => {
    canList.mockReturnValue(false)
    create(account)
    expect(query('.cannot-list')).not.toBeNull()
    expect(service.getPermissions).not.toHaveBeenCalled()
    expect(query('.save-permissions').nativeElement.disabled).toBe(true)
  })

  it('reports errors', () => {
    create(account)
    const error = jest.spyOn(toast, 'showError')
    jest
      .spyOn(service, 'updatePermissions')
      .mockReturnValue(throwError(() => new Error('no')))
    component.save()
    expect(error).toHaveBeenCalled()
    expect(component.saving()).toBe(false)
    expect(saved).not.toHaveBeenCalled()

    jest
      .spyOn(service, 'getPermissions')
      .mockReturnValue(throwError(() => new Error('no')))
    component.stored.set(null)
    component.ngOnInit()
    fixture.detectChanges()
    expect(query('.load-failed')).not.toBeNull()

    jest
      .spyOn(TestBed.inject(UserService), 'listAll')
      .mockReturnValue(throwError(() => new Error('no')))
    jest.spyOn(service, 'getPermissions').mockReturnValue(of(stored))
    error.mockClear()
    component.ngOnInit()
    expect(error).toHaveBeenCalledTimes(1)
  })
})
