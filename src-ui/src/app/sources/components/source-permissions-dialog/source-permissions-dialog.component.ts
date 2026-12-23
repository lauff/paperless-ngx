import {
  Component,
  EventEmitter,
  OnInit,
  Output,
  computed,
  effect,
  inject,
  signal,
  viewChild,
} from '@angular/core'
import { FormControl, ReactiveFormsModule } from '@angular/forms'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { catchError, forkJoin, map, of } from 'rxjs'
import {
  PermissionsFormComponent,
  PermissionsFormObject,
} from 'src/app/components/common/input/permissions/permissions-form/permissions-form.component'
import { User } from 'src/app/data/user'
import {
  PermissionAction,
  PermissionType,
  PermissionsService,
} from 'src/app/services/permissions.service'
import { UserService } from 'src/app/services/rest/user.service'
import { ToastService } from 'src/app/services/toast.service'
import {
  PermissionSet,
  PermissionsTarget,
  SourcePermissions,
  SourcePermissionsUpdate,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/**
 * Owner, users and groups of an account or source (#179), with upstream's
 * permissions form. New documents get them; existing ones only on request.
 */
@Component({
  selector: 'pngx-sources-source-permissions-dialog',
  templateUrl: './source-permissions-dialog.component.html',
  imports: [PermissionsFormComponent, ReactiveFormsModule],
})
export class SourcePermissionsDialogComponent implements OnInit {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly userService = inject(UserService)
  private readonly toastService = inject(ToastService)
  private readonly permissionsService = inject(PermissionsService)

  readonly target = signal<PermissionsTarget>(null)

  @Output() saved = new EventEmitter<void>()

  readonly users = signal<User[]>([])
  readonly stored = signal<SourcePermissions | null>(null)
  readonly loadFailed = signal(false)
  readonly inherit = signal(false)
  readonly apply = signal(false)
  readonly saving = signal(false)

  /** Upstream's pickers need the lists of users and groups. */
  readonly canList =
    this.permissionsService.currentUserCan(
      PermissionAction.View,
      PermissionType.User
    ) &&
    this.permissionsService.currentUserCan(
      PermissionAction.View,
      PermissionType.Group
    )

  readonly isDrive = computed(() => this.target()?.type === 'drive')

  readonly form = new FormControl<PermissionsFormObject>(null)
  private readonly permissionsForm = viewChild(PermissionsFormComponent)

  constructor() {
    // Only admins change the owner. The form can only be disabled as a whole.
    effect(() => {
      const form = this.permissionsForm()
      if (form && !this.stored()?.can_change_owner) {
        form.form.get('owner').disable({ emitEvent: false })
      }
    })
  }

  ngOnInit() {
    if (!this.canList) return
    forkJoin({
      stored: this.sourcesService.getPermissions(this.target()),
      users: this.userService.listAll().pipe(
        map((r) => r.results),
        catchError((e) => {
          this.toastService.showError(
            $localize`:@@sources.permissions.usersFailed:Users could not be loaded.`,
            e
          )
          return of([] as User[])
        })
      ),
    }).subscribe({
      next: ({ stored, users }) => {
        this.users.set(users)
        this.form.setValue({
          owner: stored.owner,
          set_permissions: stored.permissions,
        })
        this.inherit.set(!!stored.inherit)
        this.stored.set(stored)
      },
      error: () => this.loadFailed.set(true),
    })
  }

  private changes(): SourcePermissionsUpdate {
    const changes: SourcePermissionsUpdate = {
      apply_to_documents: this.apply(),
    }
    if (this.isDrive()) changes.inherit = this.inherit()
    if (!changes.inherit) {
      const value = this.form.value
      changes.set_permissions = value.set_permissions as PermissionSet
      if (this.stored().can_change_owner) changes.owner = value.owner ?? null
    }
    return changes
  }

  save() {
    if (this.saving() || !this.stored()) return
    const apply = this.apply()
    this.saving.set(true)
    this.sourcesService
      .updatePermissions(this.target(), this.changes())
      .subscribe({
        next: () => {
          this.toastService.showInfo(
            apply
              ? $localize`:@@sources.permissions.savedApplying:Permissions saved. Existing documents are being updated in the background.`
              : $localize`:@@sources.permissions.saved:Permissions saved.`
          )
          this.activeModal.close()
          this.saved.emit()
        },
        error: (e) => {
          this.saving.set(false)
          this.toastService.showError(
            $localize`:@@sources.page.updateFailed:Saving failed.`,
            e
          )
        },
      })
  }
}
