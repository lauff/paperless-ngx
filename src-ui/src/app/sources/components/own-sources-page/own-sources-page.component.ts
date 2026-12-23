import { Component, OnInit, inject, signal } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { forkJoin } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { PageHeaderComponent } from 'src/app/components/common/page-header/page-header.component'
import { ToastService } from 'src/app/services/toast.service'
import {
  PermissionsTarget,
  SourceAccount,
  SourceDrive,
  accountLabel,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'
import { SourceOwnerComponent } from '../source-owner/source-owner.component'
import { openPermissionsDialog } from '../source-permissions-dialog/open-permissions-dialog'

/**
 * Sources page of users without admin rights (#179): only the accounts and
 * sources they own, and only their permissions can be changed.
 */
@Component({
  selector: 'pngx-own-sources-page',
  templateUrl: './own-sources-page.component.html',
  imports: [BootstrapIconComponent, PageHeaderComponent, SourceOwnerComponent],
})
export class OwnSourcesPageComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly modalService = inject(NgbModal)
  private readonly toastService = inject(ToastService)

  readonly loading = signal(true)
  readonly accounts = signal<SourceAccount[]>([])
  readonly drives = signal<SourceDrive[]>([])

  readonly accountLabel = accountLabel

  ngOnInit() {
    this.reload()
  }

  reload() {
    this.loading.set(true)
    forkJoin({
      accounts: this.sourcesService.listAccounts(),
      drives: this.sourcesService.listDrives(),
    }).subscribe({
      next: ({ accounts, drives }) => {
        this.accounts.set(accounts)
        this.drives.set(drives)
        this.loading.set(false)
      },
      error: (e) => {
        this.loading.set(false)
        this.toastService.showError(
          $localize`:@@sources.page.loadFailed:Sources could not be loaded.`,
          e
        )
      },
    })
  }

  editPermissions(type: PermissionsTarget['type'], id: number, name: string) {
    openPermissionsDialog(this.modalService, { type, id, name }, () =>
      this.reload()
    )
  }
}
