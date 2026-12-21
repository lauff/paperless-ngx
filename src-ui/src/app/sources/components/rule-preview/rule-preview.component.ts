import { DecimalPipe } from '@angular/common'
import {
  Component,
  DestroyRef,
  OnInit,
  effect,
  inject,
  input,
  output,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import {
  Subject,
  catchError,
  debounceTime,
  map,
  of,
  switchMap,
  tap,
} from 'rxjs'
import {
  DriveTarget,
  RuleErrors,
  RulePreview,
  RuleSpec,
} from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

export const PREVIEW_DEBOUNCE_MS = 600
/** Upper bound for the automatic retry after the source throttled us. */
export const PREVIEW_MAX_RETRY_S = 300

interface PreviewRequest {
  target: DriveTarget | null
  rules: RuleSpec[] | null
  /** Editor index of each rule sent (empty rows are not sent). */
  indexes: number[]
}

/** Translate rule indexes of the API response to the editor's indexes. */
export function remapPreview(
  preview: RulePreview,
  indexes: number[],
  ruleCount: number
): RulePreview {
  const counts = new Array(ruleCount).fill(0)
  preview.rule_counts.forEach((count, apiIndex) => {
    const index = indexes[apiIndex]
    if (index !== undefined) counts[index] = count
  })
  return {
    ...preview,
    rule_counts: counts,
    excluded_samples: preview.excluded_samples.map((s) => ({
      ...s,
      rule: s.rule === null ? null : (indexes[s.rule] ?? s.rule),
    })),
  }
}

/**
 * Live dry run of path rules: how many files of the source would be indexed,
 * with sample paths. Re-runs (debounced) whenever the rules or the target
 * change. Nothing is saved.
 */
@Component({
  selector: 'pngx-sources-rule-preview',
  templateUrl: './rule-preview.component.html',
  imports: [DecimalPipe],
})
export class RulePreviewComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly destroyRef = inject(DestroyRef)

  /** The drive; ``null`` disables the preview (e.g. no folder chosen yet). */
  readonly target = input<DriveTarget | null>(null)
  /** Rules to preview; ``null`` previews the stored rules of ``target.id``. */
  readonly rules = input<RuleSpec[] | null>(null)

  readonly previewChange = output<RulePreview | null>()
  readonly errorsChange = output<RuleErrors>()

  readonly loading = signal(false)
  readonly preview = signal<RulePreview | null>(null)
  readonly error = signal<string | null>(null)
  readonly showExcluded = signal(false)

  private readonly requests = new Subject<PreviewRequest>()
  private lastRequest: PreviewRequest | null = null
  private retryTimer: ReturnType<typeof setTimeout> | null = null

  constructor() {
    effect(() => {
      // Only complete rules are sent; empty rows are still being typed.
      const rules = this.rules()
      const indexes: number[] = []
      rules?.forEach((r, i) => {
        if (r.expression?.trim()) indexes.push(i)
      })
      this.requests.next({
        target: this.target(),
        rules: rules ? indexes.map((i) => rules[i]) : null,
        indexes,
      })
    })
    this.destroyRef.onDestroy(() => this.cancelRetry())
  }

  ngOnInit() {
    this.requests
      .pipe(
        debounceTime(PREVIEW_DEBOUNCE_MS),
        tap((request) => {
          this.cancelRetry()
          this.lastRequest = request
          this.error.set(null)
        }),
        switchMap((request) => {
          if (!request.target) {
            return of<RulePreview | null>(null)
          }
          this.loading.set(true)
          return this.sourcesService
            .preview(request.target, request.rules)
            .pipe(
              map((result) =>
                request.rules
                  ? remapPreview(result, request.indexes, this.rules().length)
                  : result
              ),
              tap(() => this.errorsChange.emit([])),
              catchError((e) => {
                this.handleError(e, request.indexes)
                return of<RulePreview | null>(null)
              })
            )
        }),
        map((result) => {
          this.loading.set(false)
          return result
        }),
        takeUntilDestroyed(this.destroyRef)
      )
      .subscribe((result) => {
        this.preview.set(result)
        this.previewChange.emit(result)
      })
  }

  ruleLabel(index: number): string {
    return this.rules()?.[index]?.expression ?? '#' + (index + 1)
  }

  private cancelRetry() {
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer)
      this.retryTimer = null
    }
  }

  /** Try the same preview again once the source's pause has passed. */
  private scheduleRetry(seconds: number) {
    const request = this.lastRequest
    if (!request) return
    this.cancelRetry()
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null
      this.requests.next(request)
    }, seconds * 1000)
  }

  /** Map the rule list sent to the API back to the editor's indexes. */
  private handleError(e: any, indexes: number[]) {
    const body = e?.error ?? {}
    if (Array.isArray(body.rules)) {
      const errors: RuleErrors = (this.rules() ?? []).map(() => ({}))
      body.rules.forEach((entry, apiIndex: number) => {
        const index = indexes[apiIndex]
        if (index !== undefined) errors[index] = entry ?? {}
      })
      this.errorsChange.emit(errors)
      this.error.set(
        $localize`:@@sources.preview.invalidRules:Fix the invalid rules to see a preview.`
      )
      return
    }
    switch (body.code) {
      case 'preview_not_supported':
        this.error.set(
          $localize`:@@sources.preview.notSupported:This source type cannot show a preview before the first sync.`
        )
        break
      case 'throttled': {
        const seconds = Math.min(
          PREVIEW_MAX_RETRY_S,
          Math.max(1, Math.ceil(Number(body.retry_after) || 60))
        )
        this.error.set(
          $localize`:@@sources.preview.throttled:The source is throttling requests right now. The preview is retried automatically in ${seconds}:seconds: seconds.`
        )
        this.scheduleRetry(seconds)
        break
      }
      case 'reauth_required':
        this.error.set(
          $localize`:@@sources.preview.reauth:The account must be signed in again.`
        )
        break
      default:
        this.error.set(
          body.detail ||
            $localize`:@@sources.preview.failed:The preview could not be loaded.`
        )
    }
  }
}
