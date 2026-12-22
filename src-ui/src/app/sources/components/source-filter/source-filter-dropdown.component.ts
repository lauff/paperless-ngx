import {
  Component,
  EventEmitter,
  Input,
  OnInit,
  Output,
  inject,
} from '@angular/core'
import { FilterableDropdownComponent } from 'src/app/components/common/filterable-dropdown/filterable-dropdown.component'
import { SourcesService } from '../../services/sources.service'
import { SourceFilterSelectionModel } from './source-filter-selection-model'
import { SourcePathFilterComponent } from './source-path-filter.component'

/**
 * "Source" (#142) and "Source path" (#169) dropdowns in the document list's
 * filter bar. Loads the
 * drives once and renders nothing while there are none (or sources are not
 * available to the user). The selection is turned into filter rules by the
 * filter editor through `SourceFilterSelectionModel.toRules()`.
 */
@Component({
  selector: 'pngx-sources-filter-dropdown',
  templateUrl: './source-filter-dropdown.component.html',
  imports: [FilterableDropdownComponent, SourcePathFilterComponent],
  // A flex item of the filter bar only while the dropdown is shown
  host: { style: 'display: contents' },
})
export class SourceFilterDropdownComponent implements OnInit {
  private readonly sourcesService = inject(SourcesService)

  @Input({ required: true })
  selectionModel: SourceFilterSelectionModel

  @Input()
  disabled = false

  /** Fade-in state of the filter bar (upstream's `show()`). */
  @Input()
  show = true

  @Output()
  selectionModelChange = new EventEmitter<SourceFilterSelectionModel>()

  ngOnInit() {
    this.sourcesService.filterOptions().subscribe({
      next: (drives) =>
        this.selectionModel.setDrives(
          drives.map((drive) => ({ id: drive.id, name: drive.name }))
        ),
      // No permission or sources not installed: keep the dropdown hidden
      error: () => this.selectionModel.setDrives([]),
    })
  }

  onChange() {
    this.selectionModelChange.emit(this.selectionModel)
  }
}
