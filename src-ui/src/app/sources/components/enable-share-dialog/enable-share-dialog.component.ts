import { Component, OnInit, computed, inject, signal } from '@angular/core'
import { FormsModule } from '@angular/forms'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import {
  DriveTarget,
  RuleErrors,
  RulePreview,
  RuleSpec,
  SourceDrive,
  nameErrorMessage,
} from '../../data/sources'
import { AgentDevice, AgentShare } from '../../data/windows-agent'
import { SourcesService } from '../../services/sources.service'
import { WindowsAgentService } from '../../services/windows-agent.service'
import { PathTestComponent } from '../path-test/path-test.component'
import { RulePreviewComponent } from '../rule-preview/rule-preview.component'
import { RulesEditorComponent } from '../rules-editor/rules-editor.component'

/**
 * Index a folder shared by a Windows PC (#154): choose the name and the
 * include/exclude rules before the first sync, like the add-source dialog
 * does for OneDrive. Closes with the created source.
 */
@Component({
  selector: 'pngx-sources-enable-share-dialog',
  templateUrl: './enable-share-dialog.component.html',
  imports: [
    FormsModule,
    RulesEditorComponent,
    RulePreviewComponent,
    PathTestComponent,
  ],
})
export class EnableShareDialogComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)
  private readonly agentService = inject(WindowsAgentService)
  readonly activeModal = inject(NgbActiveModal)

  // Set by the opener
  readonly device = signal<AgentDevice | null>(null)
  readonly share = signal<AgentShare | null>(null)

  readonly name = signal('')
  readonly rules = signal<RuleSpec[]>([])
  readonly ruleErrors = signal<RuleErrors>([])
  readonly preview = signal<RulePreview | null>(null)
  readonly saving = signal(false)
  readonly error = signal<string | null>(null)

  /** The source the folder will become (for the path test and preview). */
  readonly target = computed<DriveTarget | null>(() => {
    const device = this.device()
    const share = this.share()
    if (!device || !share) return null
    return {
      account: device.account,
      kind: 'other',
      external_id: share.share_id,
      root_path: '/',
    }
  })

  /** Name the server picks when the field stays empty. */
  readonly defaultName = computed(() => {
    const device = this.device()
    const share = this.share()
    return share && device ? `${share.name} (${device.name})` : ''
  })

  ngOnInit() {
    this.sourcesService
      .defaultRules()
      .subscribe((rules) => this.rules.set(rules.map((r) => ({ ...r }))))
  }

  save() {
    const share = this.share()
    if (!share || this.saving()) return
    this.saving.set(true)
    this.error.set(null)
    this.ruleErrors.set([])
    const name = this.name().trim()
    this.agentService
      .enableShare(share.id, {
        ...(name ? { name } : {}),
        rules: this.rules()
          .filter((r) => r.expression?.trim())
          .map((r) => ({ ...r, expression: r.expression.trim() })),
      })
      .subscribe({
        next: (drive: SourceDrive) => {
          this.saving.set(false)
          this.activeModal.close(drive)
        },
        error: (e) => {
          this.saving.set(false)
          this.setError(e)
        },
      })
  }

  private setError(e: any) {
    const body = e?.error ?? {}
    if (Array.isArray(body.rules)) {
      const sent = this.rules()
      const errors: RuleErrors = sent.map(() => ({}))
      let apiIndex = 0
      sent.forEach((r, i) => {
        if (r.expression?.trim()) errors[i] = body.rules[apiIndex++] ?? {}
      })
      this.ruleErrors.set(errors)
      this.error.set(
        $localize`:@@sources.add.invalidRules:Some rules are invalid.`
      )
      return
    }
    if (body.code === 'share_missing') {
      this.error.set(
        $localize`:@@sources.agent.shareMissing:The PC no longer shares this folder.`
      )
      return
    }
    if (body.code === 'revoked') {
      this.error.set(
        $localize`:@@sources.agent.deviceRevoked:The pairing of this PC was revoked.`
      )
      return
    }
    const messages: string[] = []
    if (body.name) messages.push(nameErrorMessage(body.name))
    if (Array.isArray(body.short_name)) messages.push(body.short_name.join(' '))
    if (typeof body.detail === 'string') messages.push(body.detail)
    this.error.set(
      messages.join(' ') ||
        $localize`:@@sources.agent.enableFailed:The folder could not be enabled.`
    )
  }
}
