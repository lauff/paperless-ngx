import { Injectable, inject, signal } from '@angular/core'
import { SourcesService } from './sources.service'

/** Larger explicit selections are left to the backend check */
export const MAX_CHECKED_SELECTION = 10000

function selectionKey(selected: Set<number>): string {
  return Array.from(selected)
    .sort((a, b) => a - b)
    .join(',')
}

interface SelectionState {
  key: string
  hasIndexed: boolean
  blocked: Set<string>
}

/**
 * Whether a selection in the document list contains documents indexed from
 * a source, for the small hook in upstream's bulk editor: file operations
 * the backend rejects for them (rotate, merge, …) are disabled up front.
 *
 * Only explicit selections are checked. For "select all" (a filter-based
 * selection) and on errors nothing is disabled; the backend still rejects
 * the operation, so originals are never changed either way.
 */
@Injectable({ providedIn: 'root' })
export class SourcesSelectionService {
  private readonly sourcesService = inject(SourcesService)
  private readonly state = signal<SelectionState | null>(null)
  private requestedKey: string | null = null

  blocks(
    selected: Set<number> | undefined,
    operation: string,
    allSelected = false
  ): boolean {
    if (allSelected || !selected?.size) return false
    if (selected.size > MAX_CHECKED_SELECTION) return false
    const state = this.state()
    return (
      state?.key === selectionKey(selected) &&
      state.hasIndexed &&
      state.blocked.has(operation)
    )
  }

  /**
   * Ask the backend about the current selection. Called when the actions
   * menu opens, so the list itself makes no extra requests.
   */
  check(open: boolean, selected: Set<number> | undefined, allSelected = false) {
    if (!open || allSelected || !selected?.size) return
    if (selected.size > MAX_CHECKED_SELECTION) return
    const key = selectionKey(selected)
    if (key === this.requestedKey) return
    this.requestedKey = key
    this.load(
      key,
      key.split(',').map((id) => Number(id))
    )
  }

  /** Tooltip for a blocked bulk action, null when it is allowed */
  blockedHint(
    selected: Set<number> | undefined,
    operation: string,
    allSelected = false
  ): string | null {
    return this.blocks(selected, operation, allSelected)
      ? $localize`:@@sources.bulk.blocked:Not available: the selection contains documents indexed from a source. Paperless never changes their originals.`
      : null
  }

  private load(key: string, ids: number[]) {
    this.sourcesService.indexedDocuments(ids).subscribe({
      next: (result) => {
        if (this.requestedKey !== key) return // selection changed meanwhile
        this.state.set({
          key,
          hasIndexed: result.indexed.length > 0,
          blocked: new Set(result.blocked_operations),
        })
      },
      error: () => {
        // allow asking again on the next open
        if (this.requestedKey === key) this.requestedKey = null
        this.state.set({ key, hasIndexed: false, blocked: new Set() })
      },
    })
  }
}
