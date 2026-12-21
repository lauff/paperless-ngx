import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import {
  FilterableDropdownComponent,
  LogicalOperator,
} from 'src/app/components/common/filterable-dropdown/filterable-dropdown.component'
import { ToggleableItemState } from 'src/app/components/common/filterable-dropdown/toggleable-dropdown-button/toggleable-dropdown-button.component'
import { FilterPipe } from 'src/app/pipes/filter.pipe'
import { environment } from 'src/environments/environment'
import { FILTER_SOURCE_DRIVE_ANY } from '../../data/source-filter'
import { SourceFilterDropdownComponent } from './source-filter-dropdown.component'
import { SourceFilterSelectionModel } from './source-filter-selection-model'

const url = `${environment.apiBaseUrl}sources/filter-options/`

describe('SourceFilterDropdownComponent', () => {
  let fixture: ComponentFixture<SourceFilterDropdownComponent>
  let component: SourceFilterDropdownComponent
  let http: HttpTestingController

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [SourceFilterDropdownComponent],
      providers: [
        FilterPipe,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    http = TestBed.inject(HttpTestingController)
    fixture = TestBed.createComponent(SourceFilterDropdownComponent)
    component = fixture.componentInstance
    component.selectionModel = new SourceFilterSelectionModel()
  })

  afterEach(() => http.verify())

  function dropdown() {
    return fixture.debugElement.query(By.directive(FilterableDropdownComponent))
  }

  it('shows the dropdown once drives are loaded', () => {
    fixture.detectChanges()
    expect(dropdown()).toBeNull()
    http.expectOne(url).flush([
      {
        id: 4,
        name: 'Business',
        short_name: 'business',
        kind: 'onedrive',
        account_name: 'Work',
        document_count: 3,
      },
    ])
    fixture.detectChanges()
    expect(dropdown()).not.toBeNull()
    expect(component.selectionModel.items.map((i) => i.name)).toEqual([
      'Not indexed',
      'Business',
    ])
    expect(fixture.nativeElement.textContent).toContain('Source')
  })

  it('stays hidden without drives', () => {
    fixture.detectChanges()
    http.expectOne(url).flush([])
    fixture.detectChanges()
    expect(dropdown()).toBeNull()
  })

  it('stays hidden when the drives cannot be read', () => {
    fixture.detectChanges()
    http.expectOne(url).flush('no', { status: 403, statusText: 'Forbidden' })
    fixture.detectChanges()
    expect(dropdown()).toBeNull()
    expect(component.selectionModel.toRules()).toEqual([])
  })

  it('emits the model when the selection changes', () => {
    const emitted = jest.fn()
    component.selectionModelChange.subscribe(emitted)
    fixture.detectChanges()
    http.expectOne(url).flush([
      {
        id: 4,
        name: 'Business',
        short_name: 'business',
        kind: 'onedrive',
        account_name: 'Work',
        document_count: 3,
      },
    ])
    fixture.detectChanges()
    component.selectionModel.logicalOperator = LogicalOperator.Or
    component.selectionModel.set(4, ToggleableItemState.Selected)
    expect(emitted).toHaveBeenCalledWith(component.selectionModel)
    expect(component.selectionModel.toRules()).toEqual([
      { rule_type: FILTER_SOURCE_DRIVE_ANY, value: '4' },
    ])
  })
})
