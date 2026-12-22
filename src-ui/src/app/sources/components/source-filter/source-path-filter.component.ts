import { NgClass } from '@angular/common'
import {
  Component,
  ElementRef,
  EventEmitter,
  Input,
  OnDestroy,
  Output,
  ViewChild,
} from '@angular/core'
import { FormsModule } from '@angular/forms'
import { NgbDropdownModule } from '@ng-bootstrap/ng-bootstrap'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ClearableBadgeComponent } from 'src/app/components/common/clearable-badge/clearable-badge.component'
import { pngxPopperOptions } from 'src/app/utils/popper-options'
import { SourceFilterSelectionModel } from './source-filter-selection-model'

/** Typing pause before the list is filtered, like the text filter's. */
const DEBOUNCE_MS = 400

/**
 * "Source path" dropdown of the filter bar (#169): a text the path in the
 * source contains, or a pattern with wildcards. The text lives in the
 * selection model, so rules, saved views and "Reset filters" work like for
 * the source selection.
 */
@Component({
  selector: 'pngx-source-path-filter',
  templateUrl: './source-path-filter.component.html',
  styleUrls: ['./source-path-filter.component.scss'],
  imports: [
    BootstrapIconComponent,
    ClearableBadgeComponent,
    FormsModule,
    NgbDropdownModule,
    NgClass,
  ],
})
export class SourcePathFilterComponent implements OnDestroy {
  readonly popperOptions = pngxPopperOptions

  @Input({ required: true })
  selectionModel: SourceFilterSelectionModel

  @Input()
  disabled = false

  @Output()
  pathChange = new EventEmitter<void>()

  @ViewChild('pathInput')
  pathInput: ElementRef<HTMLInputElement>

  private timer: ReturnType<typeof setTimeout>

  get active(): boolean {
    return !!this.selectionModel.path().trim()
  }

  onOpenChange(open: boolean) {
    if (open) setTimeout(() => this.pathInput?.nativeElement.focus())
  }

  onInput(text: string) {
    this.selectionModel.path.set(text)
    clearTimeout(this.timer)
    this.timer = setTimeout(() => this.apply(), DEBOUNCE_MS)
  }

  /** Filter now (Enter, or the end of the typing pause). */
  apply() {
    clearTimeout(this.timer)
    this.pathChange.emit()
  }

  clear() {
    this.selectionModel.path.set('')
    this.apply()
  }

  ngOnDestroy() {
    clearTimeout(this.timer)
  }
}
