import { Injectable, inject, signal } from '@angular/core'
import { DeleteOutcome, DocumentSources } from '../data/sources'
import { SourcesService } from './sources.service'

/**
 * Source state of documents, for the small hooks in upstream's document
 * detail: hide file operations the backend blocks for indexed documents and
 * explain in the delete dialog what happens to the original in the source.
 *
 * Loads lazily on first use per document and caches the answer. Errors
 * (sources not installed, no permission) count as "no source state", so
 * upstream behaviour is unchanged.
 */
@Injectable({ providedIn: 'root' })
export class SourcesDocumentStateService {
  private readonly sourcesService = inject(SourcesService)
  private readonly states = signal<Record<number, DocumentSources | null>>({})
  private readonly requested = new Set<number>()

  get(documentId: number | undefined): DocumentSources | null {
    if (!documentId) return null
    if (!this.requested.has(documentId)) {
      this.requested.add(documentId)
      this.load(documentId)
    }
    return this.states()[documentId] ?? null
  }

  refresh(documentId: number) {
    this.requested.add(documentId)
    this.load(documentId)
  }

  /** Whether the backend rejects ``operation`` (a bulk_edit method name) */
  blocks(documentId: number | undefined, operation: string): boolean {
    return (
      this.get(documentId)?.blocked_operations?.includes(operation) ?? false
    )
  }

  /** Tooltip for a blocked action, null when the action is allowed */
  blockedHint(
    documentId: number | undefined,
    operation: string
  ): string | null {
    return this.blocks(documentId, operation)
      ? $localize`:@@sources.actions.blocked:Not available: the original lives in a source, and Paperless never changes the content of these files.`
      : null
  }

  /** Extra sentence for the delete dialog, empty for upstream documents */
  deleteNote(documentId: number | undefined): string {
    const state = this.get(documentId)
    return state?.external ? ` ${this.deleteText(state.on_delete)}` : ''
  }

  private deleteText(outcome: DeleteOutcome | undefined): string {
    switch (outcome) {
      case 'recycle_bin':
        return $localize`:@@sources.delete.recycleBin:The original file is deleted in its source as well and goes to the recycle bin there.`
      case 'trash_folder':
        return $localize`:@@sources.delete.trashFolder:The original file is deleted in its source as well and goes to the Paperless trash folder there.`
      case 'gone':
        return $localize`:@@sources.delete.gone:The original file is deleted in its source as well, for good. Restoring the document does not bring it back.`
      default:
        return $localize`:@@sources.delete.note:The original file stays untouched in its source; this only affects the document in Paperless.`
    }
  }

  private load(documentId: number) {
    this.sourcesService.documentSources(documentId).subscribe({
      next: (state) => this.set(documentId, state),
      error: () => this.set(documentId, null),
    })
  }

  private set(documentId: number, state: DocumentSources | null) {
    this.states.update((states) => ({ ...states, [documentId]: state }))
  }
}
