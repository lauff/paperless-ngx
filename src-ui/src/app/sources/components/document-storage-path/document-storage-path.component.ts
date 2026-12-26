import {
  Component,
  computed,
  effect,
  inject,
  input,
  signal,
  untracked,
} from '@angular/core'
import { ToastService } from 'src/app/services/toast.service'
import { DocumentStoragePath } from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'

/**
 * Below the storage path of a document (#214): whether it follows the rules,
 * what they would assign, and a button to switch. If switching assigns another
 * storage path, upstream reloads the document as for every other change.
 */
@Component({
  selector: 'pngx-sources-document-storage-path',
  templateUrl: './document-storage-path.component.html',
})
export class DocumentStoragePathComponent {
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)

  readonly documentId = input<number | undefined>(undefined)
  /** The saved values; the state is loaded again with new ones */
  readonly saved = input<{ storage_path?: number | null } | undefined>(
    undefined
  )
  /** What the form shows */
  readonly selected = input<number | null | undefined>(undefined)
  readonly canChange = input(false)

  readonly state = signal<DocumentStoragePath | null>(null)
  readonly busy = signal(false)

  readonly unsaved = computed(
    () => (this.selected() ?? null) !== (this.saved()?.storage_path ?? null)
  )
  readonly nextPath = computed(() => {
    const state = this.state()
    return state?.result && state.result !== state.storage_path
      ? state.result_name
      : ''
  })

  constructor() {
    effect(() => {
      const id = this.documentId()
      this.saved()
      untracked(() => this.load(id))
    })
  }

  setMode(mode: DocumentStoragePath['mode']) {
    this.busy.set(true)
    this.sourcesService
      .setDocumentStoragePathMode(this.documentId(), mode)
      .subscribe({
        next: (state) => {
          this.busy.set(false)
          this.state.set(state)
        },
        error: (e) => {
          this.busy.set(false)
          this.toastService.showError(
            $localize`:@@sources.document.modeFailed:This could not be changed.`,
            e
          )
        },
      })
  }

  private load(id: number | undefined) {
    if (!id) {
      this.state.set(null)
      return
    }
    this.sourcesService.documentStoragePath(id).subscribe({
      next: (state) => {
        if (this.documentId() === id) this.state.set(state)
      },
      error: () => this.state.set(null),
    })
  }
}
