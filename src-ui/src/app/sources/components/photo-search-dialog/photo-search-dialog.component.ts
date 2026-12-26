import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { Observable, Subscription, interval } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { DocumentService } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { FoundPhoto, PhotoGroup, PhotoSearch } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const PHOTOS_PAGE_SIZE = 60
export const PHOTO_SEARCH_REFRESH_MS = 5000

/**
 * Photos among the documents that are already indexed (#217): starts the
 * search in the background, shows what it found with thumbnails, and ignores
 * the selected files. Photos without text are selected at first, everything
 * less certain is not.
 */
@Component({
  selector: 'pngx-sources-photo-search-dialog',
  templateUrl: './photo-search-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class PhotoSearchDialogComponent implements OnInit {
  readonly activeModal = inject(NgbActiveModal)
  private readonly sourcesService = inject(SourcesService)
  private readonly documentService = inject(DocumentService)
  private readonly toastService = inject(ToastService)

  readonly groups: { id: PhotoGroup; label: string }[] = [
    {
      id: 'photo',
      label: $localize`:@@sources.findPhotos.groupPhoto:Photos without text`,
    },
    {
      id: 'text',
      label: $localize`:@@sources.findPhotos.groupText:Photos with text`,
    },
    {
      id: 'other',
      label: $localize`:@@sources.findPhotos.groupOther:Other images without text`,
    },
  ]

  readonly search = signal<PhotoSearch | null>(null)
  readonly error = signal(false)
  readonly busy = signal(false)
  readonly group = signal<PhotoGroup>('photo')
  /** null = not loaded yet */
  readonly photos = signal<FoundPhoto[] | null>(null)
  /** All images of the group when it was loaded */
  readonly count = signal(0)
  /** The server lists only the first images of a very large group */
  readonly limited = signal(false)
  /** Whether images are selected that nobody clicked on */
  readonly selectedByDefault = signal(true)
  readonly toggled = signal<Set<number>>(new Set())
  readonly keepOthers = signal(true)
  private readonly limit = signal(PHOTOS_PAGE_SIZE)
  /** Decided on; they may still be reported until the server is done */
  private readonly decided = new Set<number>()
  private photosRequest: Subscription | undefined

  readonly shown = computed(() => (this.photos() ?? []).slice(0, this.limit()))
  readonly selected = computed(() =>
    (this.photos() ?? []).filter((p) => this.isSelected(p))
  )
  readonly others = computed(
    () => (this.photos() ?? []).length - this.selected().length
  )
  readonly selectedNotShown = computed(
    () =>
      this.selected().length -
      this.shown().filter((p) => this.isSelected(p)).length
  )
  /** The search found more in this group since it was loaded */
  readonly hasNew = computed(
    () =>
      this.search()?.running && this.search().found[this.group()] > this.count()
  )

  constructor() {
    interval(PHOTO_SEARCH_REFRESH_MS)
      .pipe(takeUntilDestroyed())
      .subscribe(() => this.refresh())
  }

  ngOnInit() {
    this.refresh()
    this.open('photo')
  }

  private refresh() {
    this.sourcesService.photoSearch().subscribe({
      next: (search) => {
        const finished = this.search()?.running && !search.running
        this.search.set(search)
        this.error.set(false)
        // Nothing to disturb: show the first results without being asked
        if ((this.hasNew() || finished) && !this.photos()?.length) {
          this.loadPhotos()
        }
      },
      error: () => this.error.set(true),
    })
  }

  start() {
    this.control(this.sourcesService.startPhotoSearch())
  }

  stop() {
    this.control(this.sourcesService.stopPhotoSearch())
  }

  private control(request: Observable<PhotoSearch>) {
    this.busy.set(true)
    request.subscribe({
      next: (search) => {
        this.busy.set(false)
        this.search.set(search)
      },
      error: (e) => {
        this.busy.set(false)
        this.toastService.showError(
          $localize`:@@sources.findPhotos.failed:The search for photos could not be started or stopped.`,
          e
        )
      },
    })
  }

  open(group: PhotoGroup) {
    this.group.set(group)
    this.photos.set(null)
    this.limit.set(PHOTOS_PAGE_SIZE)
    this.selectAll(group === 'photo')
    this.loadPhotos()
  }

  /** Keeps what was clicked. */
  loadPhotos() {
    this.photosRequest?.unsubscribe()
    this.photosRequest = this.sourcesService
      .foundPhotos(this.group())
      .subscribe({
        next: ({ count, results }) => {
          this.count.set(count)
          this.limited.set(count > results.length)
          this.photos.set(results.filter((p) => !this.decided.has(p.document)))
        },
        error: () => this.error.set(true),
      })
  }

  isSelected(photo: FoundPhoto): boolean {
    return this.toggled().has(photo.document) !== this.selectedByDefault()
  }

  toggle(photo: FoundPhoto) {
    this.toggled.update((toggled) => {
      const result = new Set(toggled)
      if (!result.delete(photo.document)) result.add(photo.document)
      return result
    })
  }

  /** Taking out single images means that they are no photos; not selecting
   * any says nothing about them. */
  selectAll(selected: boolean) {
    this.selectedByDefault.set(selected)
    this.toggled.set(new Set())
    this.keepOthers.set(selected)
  }

  showMore() {
    this.limit.update((n) => n + PHOTOS_PAGE_SIZE)
  }

  thumbnail(photo: FoundPhoto): string {
    return this.documentService.getThumbUrl(photo.document)
  }

  decide() {
    const ignore = this.selected().map((p) => p.document)
    const keep = this.keepOthers()
      ? this.photos()
          .filter((p) => !this.isSelected(p))
          .map((p) => p.document)
      : []
    this.busy.set(true)
    this.sourcesService.decideOnPhotos(ignore, keep).subscribe({
      next: ({ ignored }) => {
        this.busy.set(false)
        for (const id of [...ignore, ...keep]) this.decided.add(id)
        this.toastService.showInfo(
          $localize`:@@sources.ignoreFiles.done:Files that are ignored from now on: ${ignored}:count:. Their documents are moved to the trash.`
        )
        this.open(this.group())
      },
      error: (e) => {
        this.busy.set(false)
        this.toastService.showError(
          $localize`:@@sources.problems.ignoreFailed:The files could not be ignored.`,
          e
        )
      },
    })
  }
}
