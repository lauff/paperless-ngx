import { Injectable, inject, signal } from '@angular/core'
import { NgbModal } from '@ng-bootstrap/ng-bootstrap'
import { ConfirmDialogComponent } from 'src/app/components/common/confirm-dialog/confirm-dialog.component'
import { DocumentSelectionQuery } from 'src/app/services/rest/document.service'
import { FilenameDatesDialogComponent } from '../components/filename-dates-dialog/filename-dates-dialog.component'
import { IgnoreFilesDialogComponent } from '../components/ignore-files-dialog/ignore-files-dialog.component'
import { StorageMovesDialogComponent } from '../components/storage-moves-dialog/storage-moves-dialog.component'
import { IndexedDocuments } from '../data/sources'
import { SourcesService } from './sources.service'
import { StoragePathRulesService } from './storage-path-rules.service'

/** Larger explicit selections are left to the backend check */
export const MAX_CHECKED_SELECTION = 10000

function selectionKey(selected: Set<number>): string {
  return Array.from(selected)
    .sort((a, b) => a - b)
    .join(',')
}

interface SelectionState {
  key: string | null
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
  private readonly modalService = inject(NgbModal)
  private readonly storagePathRules = inject(StoragePathRulesService)
  private readonly state = signal<SelectionState | null>(null)
  private requestedKey: string | null = null
  /** Whether to offer "Move to storage path"; known once the menu was opened */
  readonly canMove = signal(false)
  /** Whether to offer "Ignore files"; like ``canMove`` */
  readonly canIgnore = signal(false)
  readonly ignoreLabel = $localize`:@@sources.ignoreFiles.menu:Ignore files`
  readonly moveLabel = $localize`:@@sources.moves.menu:Move to storage path`
  readonly checksLabel = $localize`:@@sources.checks.title:Assign storage paths automatically`
  readonly datesLabel = $localize`:@@sources.dates.menu:Date created from file name`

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
    if (!open || (!allSelected && !selected?.size)) return
    if (allSelected || selected.size > MAX_CHECKED_SELECTION) {
      this.requestedKey = null
      this.load(null, [])
      return
    }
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
      ? $localize`:@@sources.bulk.blocked:Not available: the selection contains documents indexed from a source. Paperless never changes the content of these files.`
      : null
  }

  /** "Move to storage path": shows what would happen, and asks (#195). */
  openMoveDialog(selection: DocumentSelectionQuery) {
    const modal = this.modalService.open(StorageMovesDialogComponent, {
      backdrop: 'static',
      size: 'xl',
      scrollable: true,
    })
    modal.componentInstance.load(selection)
  }

  /** Sets documents back to automatic, with a preview (#214). */
  openChecksDialog(selection: DocumentSelectionQuery) {
    this.storagePathRules.openChecksDialog(selection, true)
  }

  /** "Date created from file name": shows the changes, and asks (#212). */
  openDatesDialog(selection: DocumentSelectionQuery) {
    const modal = this.modalService.open(FilenameDatesDialogComponent, {
      backdrop: 'static',
      size: 'xl',
      scrollable: true,
    })
    modal.componentInstance.load(selection)
  }

  /** "Ignore files": says what happens to the documents, and asks (#216). */
  openIgnoreDialog(selection: DocumentSelectionQuery) {
    const modal = this.modalService.open(IgnoreFilesDialogComponent, {
      backdrop: 'static',
    })
    modal.componentInstance.load(selection)
  }

  /**
   * Adds to the dialog for deleting ``selected`` what happens to files in the
   * sources (#194). Its buttons wait for the answer.
   */
  noteDeletion(
    dialog: ConfirmDialogComponent,
    selected: Set<number>,
    allSelected = false
  ) {
    const unknown = allSelected || selected.size > MAX_CHECKED_SELECTION
    dialog.buttonsEnabled.set(false)
    this.sourcesService
      .indexedDocuments(unknown ? [] : Array.from(selected))
      .subscribe({
        next: (result) => {
          const note = unknown
            ? this.unknownDeletionNote(result)
            : this.deletionNote(result)
          if (note) dialog.message = `${dialog.message} ${note}`
          dialog.buttonsEnabled.set(true) // also shows the changed text
        },
        error: () => dialog.buttonsEnabled.set(true),
      })
  }

  private unknownDeletionNote(result: IndexedDocuments): string {
    return result.sources_delete_files
      ? $localize`:@@sources.bulk.deleteUnknown:Files in sources with the mode Move-Rename-Delete are deleted as well.`
      : ''
  }

  private deletionNote(result: IndexedDocuments): string {
    const files = result.deleted_with_file?.length ?? 0
    if (!files) return ''
    const forGood = result.deleted_for_good?.length ?? 0
    const note = $localize`:@@sources.bulk.deleteFiles:Files that are deleted in their sources as well: ${files}:count:.`
    return forGood
      ? `${note} ${$localize`:@@sources.bulk.deleteForGood:Of these, deleted for good without a recycle bin: ${forGood}:count:.`}`
      : note
  }

  private load(key: string | null, ids: number[]) {
    this.sourcesService.indexedDocuments(ids).subscribe({
      next: (result) => {
        if (this.requestedKey !== key) return // selection changed meanwhile
        this.canMove.set(result.can_move_files ?? false)
        this.canIgnore.set(result.can_ignore_files ?? false)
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
