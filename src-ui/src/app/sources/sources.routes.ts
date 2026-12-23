import { inject } from '@angular/core'
import { Routes } from '@angular/router'
import { PermissionsGuard } from 'src/app/guards/permissions.guard'
import { OwnSourcesPageComponent } from './components/own-sources-page/own-sources-page.component'
import { SourcesPageComponent } from './components/sources-page/sources-page.component'
import { SourcesAccessService } from './services/sources-access.service'

/** Routes of the fork's sources UI, spread into the app frame's children. */
export const SOURCES_ROUTES: Routes = [
  {
    path: 'sources',
    component: SourcesPageComponent,
    canMatch: [() => inject(SourcesAccessService).isAdmin()],
    data: {
      componentName: 'SourcesPageComponent',
    },
  },
  {
    // everybody else: only their own sources, only the permissions (#179)
    path: 'sources',
    component: OwnSourcesPageComponent,
    canActivate: [PermissionsGuard],
    data: {
      componentName: 'OwnSourcesPageComponent',
    },
  },
]
