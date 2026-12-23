import { Component, input } from '@angular/core'

/** Who owns an account or source, i.e. its new documents (#179). */
@Component({
  selector: 'pngx-sources-source-owner',
  template: `
    @if (confirmed() === false) {
      <span
        class="text-warning owner-unconfirmed"
        i18n="@@sources.owner.unconfirmed"
        >Permissions not confirmed yet: new documents get no owner</span
      >
    } @else if (name()) {
      <span class="owner-name" i18n="@@sources.owner.name"
        >Owner: {{ name() }}</span
      >
    } @else {
      <span class="owner-none" i18n="@@sources.owner.none"
        >No owner: new documents are visible to everybody</span
      >
    }
    @if (own()) {
      <span class="owner-own ms-1" i18n="@@sources.owner.own"
        >(differs from the account)</span
      >
    }
  `,
})
export class SourceOwnerComponent {
  readonly name = input<string | null>()
  readonly confirmed = input<boolean>()
  /** The source has its own permissions instead of the account's. */
  readonly own = input(false)
}
