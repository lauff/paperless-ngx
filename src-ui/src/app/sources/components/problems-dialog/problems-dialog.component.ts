import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { Observable, Subscription } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ToastService } from 'src/app/services/toast.service'
import {
  ProblemFile,
  ProblemGroup,
  ProblemSelection,
  SourceDrive,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const PROBLEMS_PAGE_SIZE = 25

/**
 * The files of a source that could not be indexed, grouped by cause. Single
 * files or whole groups can be retried or put on the source's ignore list.
 * Files are loaded per group and page, as there can be thousands.
 */
@Component({
  selector: 'pngx-sources-problems-dialog',
  templateUrl: './problems-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class ProblemsDialogComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly toastService = inject(ToastService)
  readonly activeModal = inject(NgbActiveModal)

  // Set by the opener
  readonly drive = signal<SourceDrive | null>(null)

  /** null = not loaded yet */
  readonly groups = signal<ProblemGroup[] | null>(null)
  readonly error = signal<string | null>(null)
  readonly openCause = signal<string | null>(null)
  /** Group whose "Ignore all" waits for confirmation. */
  readonly confirming = signal<string | null>(null)
  readonly files = signal<ProblemFile[]>([])
  readonly page = signal(1)
  readonly loadingFiles = signal(false)
  readonly busy = signal(false)
  private filesRequest: Subscription | undefined

  readonly total = computed(() =>
    (this.groups() ?? []).reduce((sum, group) => sum + group.count, 0)
  )

  readonly pages = computed(() => {
    const group = this.groups()?.find((g) => g.cause === this.openCause())
    return Math.max(1, Math.ceil((group?.count ?? 0) / PROBLEMS_PAGE_SIZE))
  })

  ngOnInit() {
    this.reload()
  }

  /** Loads the groups, then the files of the open one. */
  reload() {
    const drive = this.drive()
    if (!drive?.id) return
    this.sourcesService.problemGroups(drive.id).subscribe({
      next: (groups) => {
        this.error.set(null)
        this.groups.set(groups)
        if (!groups.some((g) => g.cause === this.openCause())) {
          this.close()
        }
        if (this.openCause()) {
          this.loadFiles(Math.min(this.page(), this.pages()))
        } else if (groups.length === 1) {
          this.toggle(groups[0])
        }
      },
      error: () => this.showLoadError(),
    })
  }

  private showLoadError() {
    this.error.set(
      $localize`:@@sources.problems.loadFailed:The problems could not be loaded.`
    )
  }

  private close() {
    this.filesRequest?.unsubscribe()
    this.loadingFiles.set(false)
    this.openCause.set(null)
    this.files.set([])
    this.page.set(1)
  }

  toggle(group: ProblemGroup) {
    const wasOpen = this.openCause() === group.cause
    this.close()
    if (wasOpen) return
    this.openCause.set(group.cause)
    this.loadFiles(1)
  }

  loadFiles(page: number) {
    const cause = this.openCause()
    if (!cause) return
    this.filesRequest?.unsubscribe()
    this.loadingFiles.set(true)
    this.filesRequest = this.sourcesService
      .listProblems(this.drive().id, cause, page, PROBLEMS_PAGE_SIZE)
      .subscribe({
        next: (result) => {
          this.loadingFiles.set(false)
          this.files.set(result.results)
          this.page.set(page)
        },
        error: () => {
          this.loadingFiles.set(false)
          this.showLoadError()
        },
      })
  }

  // --- actions ---

  retryFile(file: ProblemFile) {
    this.retry({ ids: [file.id] })
  }

  retryGroup(group: ProblemGroup) {
    this.retry({ cause: group.cause })
  }

  retryAll() {
    this.runRetry(this.sourcesService.retryFailed(this.drive().id))
  }

  private retry(selection: ProblemSelection) {
    this.runRetry(this.sourcesService.retryProblems(this.drive().id, selection))
  }

  private runRetry(request: Observable<{ queued: number }>) {
    this.run(
      request,
      ({ queued }) =>
        $localize`:@@sources.problems.retried:Queued again: ${queued}:count:`,
      $localize`:@@sources.page.retryFailedError:The failed files could not be queued again.`
    )
  }

  ignoreFile(file: ProblemFile) {
    this.ignore({ ids: [file.id] })
  }

  ignoreGroup(group: ProblemGroup) {
    this.confirming.set(null)
    this.ignore({ cause: group.cause })
  }

  private ignore(selection: ProblemSelection) {
    this.run(
      this.sourcesService.ignoreProblems(this.drive().id, selection),
      ({ ignored }) =>
        $localize`:@@sources.problems.ignored:Ignored from now on: ${ignored}:count:`,
      $localize`:@@sources.problems.ignoreFailed:The files could not be ignored.`
    )
  }

  private run<T>(
    request: Observable<T>,
    success: (result: T) => string,
    failure: string
  ) {
    if (this.busy()) return
    this.busy.set(true)
    request.subscribe({
      next: (result) => {
        this.busy.set(false)
        this.toastService.showInfo(success(result))
        this.reload()
      },
      error: (e) => {
        this.busy.set(false)
        this.toastService.showError(failure, e)
      },
    })
  }

  // --- texts ---

  causeLabel(cause: string): string {
    switch (cause) {
      case 'unsupported_type':
        return $localize`:@@sources.problems.cause.unsupportedType:File type not supported`
      case 'password':
        return $localize`:@@sources.problems.cause.password:Password protected`
      case 'service_unavailable':
        return $localize`:@@sources.problems.cause.serviceUnavailable:Conversion service not reachable`
      case 'damaged':
        return $localize`:@@sources.problems.cause.damaged:File damaged or not readable`
      case 'conversion_failed':
        return $localize`:@@sources.problems.cause.conversionFailed:Conversion of an Office file or email failed`
      case 'interrupted':
        return $localize`:@@sources.problems.cause.interrupted:Processing was interrupted`
      case 'source_error':
        return $localize`:@@sources.problems.cause.sourceError:File could not be fetched`
      case 'processing_failed':
        return $localize`:@@sources.problems.cause.processingFailed:Text recognition or processing failed`
      default:
        return $localize`:@@sources.problems.cause.other:Other cause`
    }
  }

  causeHint(cause: string): string {
    switch (cause) {
      case 'unsupported_type':
        return $localize`:@@sources.problems.hint.unsupportedType:Paperless cannot read the content of these files. Often it does not match the file extension.`
      case 'password':
        return $localize`:@@sources.problems.hint.password:Paperless can only read these files without a password.`
      case 'service_unavailable':
        return $localize`:@@sources.problems.hint.serviceUnavailable:Tika or Gotenberg did not answer. Check the services, then retry.`
      case 'damaged':
        return $localize`:@@sources.problems.hint.damaged:Check whether these files can still be opened. A corrected file is indexed automatically.`
      case 'conversion_failed':
        return $localize`:@@sources.problems.hint.conversionFailed:Tika or Gotenberg could not process these files. They may be damaged or password protected.`
      case 'interrupted':
        return $localize`:@@sources.problems.hint.interrupted:For example by a restart or because it took too long. Retrying often helps.`
      case 'source_error':
        return $localize`:@@sources.problems.hint.sourceError:Downloading or temporarily storing the file failed. Retrying often helps.`
      default:
        return $localize`:@@sources.problems.hint.other:The message of each file shows the details.`
    }
  }
}
