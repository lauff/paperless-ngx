import { Clipboard } from '@angular/cdk/clipboard'
import {
  Component,
  DestroyRef,
  EventEmitter,
  OnInit,
  Output,
  computed,
  inject,
  signal,
} from '@angular/core'
import { takeUntilDestroyed } from '@angular/core/rxjs-interop'
import { NgbActiveModal } from '@ng-bootstrap/ng-bootstrap'
import { Subscription, interval, switchMap } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { PairingCode } from '../../data/windows-agent'
import { WindowsAgentService } from '../../services/windows-agent.service'

/** How often the dialog asks whether the code was used. */
export const PAIRING_POLL_MS = 3000

export type PairingState =
  'creating' | 'waiting' | 'paired' | 'expired' | 'error'

/**
 * "Add Windows PC": creates a single-use pairing code, shows it with a
 * countdown and copy buttons, and waits until the agent on the PC used it.
 */
@Component({
  selector: 'pngx-sources-pair-windows-pc-dialog',
  templateUrl: './pair-windows-pc-dialog.component.html',
  imports: [BootstrapIconComponent],
})
export class PairWindowsPcDialogComponent implements OnInit {
  private readonly agentService = inject(WindowsAgentService)
  private readonly clipboard = inject(Clipboard)
  private readonly destroyRef = inject(DestroyRef)
  readonly activeModal = inject(NgbActiveModal)

  /** Emits the id of the newly paired device. */
  @Output() paired = new EventEmitter<number>()

  readonly state = signal<PairingState>('creating')
  readonly pairing = signal<PairingCode | null>(null)
  readonly now = signal(Date.now())
  readonly copied = signal<'link' | 'code' | null>(null)

  /** Seconds until the code expires (0 when expired). */
  readonly secondsLeft = computed(() => {
    const pairing = this.pairing()
    if (!pairing) return 0
    const left = Math.ceil((Date.parse(pairing.expires) - this.now()) / 1000)
    return Math.max(0, left)
  })

  readonly countdown = computed(() => {
    const seconds = this.secondsLeft()
    const m = Math.floor(seconds / 60)
    const s = seconds % 60
    return `${m}:${s.toString().padStart(2, '0')}`
  })

  private polling: Subscription | null = null
  private ticking: Subscription | null = null

  ngOnInit() {
    this.createCode()
  }

  createCode() {
    this.stop()
    this.state.set('creating')
    this.pairing.set(null)
    this.copied.set(null)
    this.agentService.createPairingCode().subscribe({
      next: (pairing) => {
        this.pairing.set(pairing)
        this.now.set(Date.now())
        this.state.set('waiting')
        this.start(pairing)
      },
      error: () => this.state.set('error'),
    })
  }

  private start(pairing: PairingCode) {
    this.ticking = interval(1000)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        this.now.set(Date.now())
        if (this.state() === 'waiting' && this.secondsLeft() === 0) {
          this.stop()
          this.state.set('expired')
        }
      })
    this.polling = interval(PAIRING_POLL_MS)
      .pipe(
        switchMap(() => this.agentService.getPairingCode(pairing.id)),
        takeUntilDestroyed(this.destroyRef)
      )
      .subscribe({
        next: (current) => {
          if (current.used && this.state() === 'waiting') {
            this.stop()
            this.state.set('paired')
            if (current.device !== null) this.paired.emit(current.device)
          }
        },
        // keep the code visible; the next attempt of the user creates a new one
        error: () => {
          this.stop()
          this.state.set('error')
        },
      })
  }

  private stop() {
    this.polling?.unsubscribe()
    this.ticking?.unsubscribe()
    this.polling = null
    this.ticking = null
  }

  copy(what: 'link' | 'code') {
    const pairing = this.pairing()
    const text = what === 'link' ? pairing?.pair_url : pairing?.code
    if (!text) return
    if (this.clipboard.copy(text)) {
      this.copied.set(what)
      setTimeout(() => {
        if (this.copied() === what) this.copied.set(null)
      }, 3000)
    }
  }

  close() {
    this.stop()
    this.activeModal.close()
  }
}
