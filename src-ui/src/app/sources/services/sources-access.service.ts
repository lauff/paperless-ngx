import { Injectable, inject, signal } from '@angular/core'
import { PermissionsService } from 'src/app/services/permissions.service'
import { SettingsService } from 'src/app/services/settings.service'
import { SourcesService } from './sources.service'

/**
 * Who gets the Sources page (#179): admins the full one, owners of an account
 * or source a reduced one, everybody else none.
 */
@Injectable({ providedIn: 'root' })
export class SourcesAccessService {
  private readonly permissionsService = inject(PermissionsService)
  private readonly settingsService = inject(SettingsService)
  private readonly sourcesService = inject(SourcesService)

  private readonly hasSources = signal(false)

  constructor() {
    if (!this.settingsService.currentUser || this.isAdmin()) return
    this.sourcesService.status().subscribe({
      next: (status) => this.hasSources.set(!!status.has_sources),
      error: () => {}, // no entry in the menu
    })
  }

  pageVisible(): boolean {
    return this.isAdmin() || this.hasSources()
  }

  isAdmin(): boolean {
    return (
      !!this.permissionsService.isAdmin() ||
      !!this.permissionsService.isSuperUser()
    )
  }
}
