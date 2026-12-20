import { Component, computed, inject, input, model } from '@angular/core'
import { FormsModule } from '@angular/forms'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { RuleErrors, RuleKind, RuleSpec } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

interface IndexedRule {
  index: number
  rule: RuleSpec
}

/**
 * Edits the include and exclude rules of a source. The rules are one ordered
 * list (``rules``); the editor shows includes and excludes separately and
 * keeps the indexes stable, so ``errors`` and ``ruleCounts`` (both by index,
 * as returned by the API) line up with the rows.
 */
@Component({
  selector: 'pngx-sources-rules-editor',
  templateUrl: './rules-editor.component.html',
  imports: [FormsModule, BootstrapIconComponent],
})
export class RulesEditorComponent {
  private readonly sourcesService = inject(SourcesService)

  readonly rules = model<RuleSpec[]>([])
  readonly errors = input<RuleErrors>([])
  readonly ruleCounts = input<number[] | null>(null)
  readonly disabled = input(false)

  // Braces cannot appear literally in i18n text (ICU syntax)
  readonly alternativesExample = '{a,b}'

  readonly includes = computed(() => this.byKind('include'))
  readonly excludes = computed(() => this.byKind('exclude'))

  private byKind(kind: RuleKind): IndexedRule[] {
    return this.rules()
      .map((rule, index) => ({ index, rule }))
      .filter((r) => r.rule.kind === kind)
  }

  errorFor(index: number): string | null {
    const entry = this.errors()?.[index]
    return entry?.expression?.join(' ') || entry?.kind?.join(' ') || null
  }

  countFor(index: number): number | null {
    const counts = this.ruleCounts()
    return counts && index < counts.length ? counts[index] : null
  }

  add(kind: RuleKind) {
    this.rules.set([...this.rules(), { kind, expression: '', comment: '' }])
  }

  remove(index: number) {
    this.rules.set(this.rules().filter((_, i) => i !== index))
  }

  update(index: number, changes: Partial<RuleSpec>) {
    this.rules.set(
      this.rules().map((rule, i) =>
        i === index ? { ...rule, ...changes } : rule
      )
    )
  }

  loadDefaults() {
    this.sourcesService
      .defaultRules()
      .subscribe((rules) => this.rules.set(rules.map((r) => ({ ...r }))))
  }

  clear() {
    this.rules.set([])
  }
}
