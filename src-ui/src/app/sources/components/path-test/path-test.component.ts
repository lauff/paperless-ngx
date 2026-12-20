import { Component, inject, input, signal } from '@angular/core'
import { FormsModule } from '@angular/forms'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { DriveTarget, RuleSpec, RuleTestResult } from '../../data/sources'
import { SourcesService } from '../../services/sources.service'

/** "Would this path be indexed, and which rule decided?" */
@Component({
  selector: 'pngx-sources-path-test',
  templateUrl: './path-test.component.html',
  imports: [FormsModule, BootstrapIconComponent],
})
export class PathTestComponent {
  private readonly sourcesService = inject(SourcesService)

  readonly target = input<DriveTarget | null>(null)
  /** Unsaved rules to test against; ``null`` uses the stored rules. */
  readonly rules = input<RuleSpec[] | null>(null)

  readonly path = signal('')
  readonly result = signal<RuleTestResult | null>(null)
  readonly ruleExpression = signal<string | null>(null)
  readonly error = signal<string | null>(null)
  readonly testing = signal(false)

  test() {
    const target = this.target()
    const path = this.path().trim()
    if (!target || !path) return
    const rules = this.rules()
    // Empty rows are not sent; remember the editor index of each sent rule.
    const indexes: number[] = []
    rules?.forEach((r, i) => {
      if (r.expression?.trim()) indexes.push(i)
    })
    this.testing.set(true)
    this.error.set(null)
    this.sourcesService
      .testPath(target, path, rules ? indexes.map((i) => rules[i]) : null)
      .subscribe({
        next: (result) => {
          this.testing.set(false)
          this.result.set(result)
          // Show the rule as typed in the editor, not the normalized form
          const typed =
            rules && result.rule !== null ? rules[indexes[result.rule]] : null
          this.ruleExpression.set(typed?.expression ?? result.expression)
        },
        error: (e) => {
          this.testing.set(false)
          this.result.set(null)
          const body = e?.error ?? {}
          this.error.set(
            body.path?.join(' ') ||
              (body.rules
                ? $localize`:@@sources.test.invalidRules:Fix the invalid rules first.`
                : $localize`:@@sources.test.failed:The path could not be tested.`)
          )
        },
      })
  }
}
