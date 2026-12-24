import {
  Component,
  OnInit,
  computed,
  forwardRef,
  inject,
  input,
  signal,
} from '@angular/core'
import { ControlValueAccessor, NG_VALUE_ACCESSOR } from '@angular/forms'
import {
  StorageLocationChange,
  StorageLocationOption,
  StoragePathTarget,
  locationLabel,
  modeLabel,
} from '../../data/storage-location'
import { SourcesService } from '../../services/sources.service'

/** The option of a source that was removed. */
const REMOVED = 'removed'

/**
 * Storage location of a storage path (#187): where its files go. Part of
 * upstream's storage path dialog. Its value is the change to save, ``null``
 * as long as nothing changed; without access to the locations it stays hidden.
 */
@Component({
  selector: 'pngx-sources-storage-location',
  templateUrl: './storage-location.component.html',
  providers: [
    {
      provide: NG_VALUE_ACCESSOR,
      useExisting: forwardRef(() => StorageLocationComponent),
      multi: true,
    },
  ],
})
export class StorageLocationComponent implements OnInit, ControlValueAccessor {
  private readonly sourcesService = inject(SourcesService)

  readonly storagePathId = input<number | undefined>(undefined)
  /** Error response of the dialog */
  readonly errors = input<Record<string, unknown> | null>(null)

  readonly loaded = signal(false)
  readonly disabled = signal(false)
  readonly selected = signal<string>('current')
  private readonly target = signal<StoragePathTarget | undefined>(undefined)
  private readonly drives = signal<StorageLocationOption[]>([])

  /** The path points to a source the user may not change. */
  readonly locked = computed(() => {
    const target = this.target()
    return (
      target?.location === 'source' &&
      !target.source_removed &&
      !this.drives().some((drive) => drive.id === target.drive)
    )
  })

  readonly removed = computed(() => this.selected() === REMOVED)

  readonly readOnly = computed(() =>
    this.drives().some(
      (drive) => `${drive.id}` === this.selected() && drive.mode === 'read_only'
    )
  )

  readonly options = computed<{ id: number | string; label: string }[]>(() => {
    const options: { id: number | string; label: string }[] = this.drives().map(
      (drive) => ({
        id: drive.id,
        label:
          drive.mode === 'read_only'
            ? `${drive.name} (${modeLabel(drive.mode)})`
            : drive.name,
      })
    )
    if (this.locked() || this.target()?.source_removed) {
      options.unshift({
        id: valueOf(this.target()),
        label: locationLabel(this.target()),
      })
    }
    return options
  })

  readonly error = computed(() => {
    const error = this.errors()?.['drive'] ?? this.errors()?.['location']
    return Array.isArray(error) ? error.join(' ') : (error as string)
  })

  private changed: (value: StorageLocationChange | null) => void = () => {}
  touched: () => void = () => {}

  ngOnInit() {
    this.sourcesService.storagePathTargets().subscribe({
      next: ({ storage_paths, drives }) => {
        const id = this.storagePathId()
        const target = storage_paths.find((path) => path.id === id)
        if (id && !target) return
        this.drives.set(drives)
        this.target.set(target)
        this.selected.set(valueOf(target))
        this.loaded.set(true)
      },
      error: () => {},
    })
  }

  select(value: string) {
    this.selected.set(value)
    if (value === valueOf(this.target())) {
      this.changed(null)
    } else if (value === 'current' || value === 'paperless') {
      this.changed({ location: value, drive: null })
    } else {
      this.changed({ location: 'source', drive: Number(value) })
    }
  }

  // the dialog only reads the value
  writeValue() {}

  registerOnChange(fn: (value: StorageLocationChange | null) => void) {
    this.changed = fn
  }

  registerOnTouched(fn: () => void) {
    this.touched = fn
  }

  setDisabledState(disabled: boolean) {
    this.disabled.set(disabled)
  }
}

function valueOf(target: StoragePathTarget | undefined): string {
  if (!target) return 'current'
  if (target.location !== 'source') return target.location
  return target.source_removed ? REMOVED : `${target.drive}`
}
