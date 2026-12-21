import { Routes } from '@angular/router'
import { PermissionsGuard } from 'src/app/guards/permissions.guard'
import { SourcesPageComponent } from './components/sources-page/sources-page.component'

/** Routes of the fork's sources UI, spread into the app frame's children. */
export const SOURCES_ROUTES: Routes = [
  {
    path: 'sources',
    component: SourcesPageComponent,
    canActivate: [PermissionsGuard],
    data: {
      requireAdmin: true,
      componentName: 'SourcesPageComponent',
    },
  },
]
