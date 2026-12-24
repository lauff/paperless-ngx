import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { By } from '@angular/platform-browser'
import { of, throwError } from 'rxjs'
import { StoragePathTarget } from '../../data/storage-location'
import { SourcesService } from '../../services/sources.service'
import { StorageLocationComponent } from './storage-location.component'

const target = (changes: Partial<StoragePathTarget>): StoragePathTarget => ({
  id: 5,
  name: 'Invoices',
  path: 'Invoices/{{ title }}',
  location: 'current',
  drive: null,
  drive_name: '',
  source_removed: false,
  review: '',
  original_path: '',
  suggested_drive: null,
  suggested_path: '',
  ...changes,
})

describe('StorageLocationComponent', () => {
  let fixture: ComponentFixture<StorageLocationComponent>
  let component: StorageLocationComponent
  let service: SourcesService
  let changed: jest.Mock

  const query = (css: string) => fixture.debugElement.query(By.css(css))
  const select = () => query('select').nativeElement as HTMLSelectElement
  const hint = () => query('.location-hint').nativeElement.textContent

  function create(entry: StoragePathTarget | null, id = entry?.id) {
    jest.spyOn(service, 'storagePathTargets').mockReturnValue(
      of({
        storage_paths: entry ? [entry] : [],
        drives: [
          { id: 1, name: 'Business', mode: 'upload_only' },
          { id: 2, name: 'Archive', mode: 'read_only' },
        ],
      })
    )
    build(id)
  }

  function build(id?: number) {
    fixture = TestBed.createComponent(StorageLocationComponent)
    component = fixture.componentInstance
    fixture.componentRef.setInput('storagePathId', id)
    changed = jest.fn()
    component.registerOnChange(changed)
    fixture.detectChanges()
  }

  function choose(value: string) {
    select().value = value
    select().dispatchEvent(new Event('change'))
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [StorageLocationComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    service = TestBed.inject(SourcesService)
  })

  it('offers the current location, sources and Paperless', () => {
    create(null)
    expect([...select().options].map((o) => o.text)).toEqual([
      'Current location',
      'Business',
      'Archive (Read Only)',
      'Paperless',
    ])
    expect(select().value).toBe('current')
    expect(hint()).toContain('stay in their source')
  })

  it('reports only changes', () => {
    create(target({ location: 'source', drive: 1, drive_name: 'Business' }))
    expect(select().value).toBe('1')
    expect(hint()).toContain('stored in this source')
    choose('paperless')
    expect(changed).toHaveBeenLastCalledWith({
      location: 'paperless',
      drive: null,
    })
    expect(hint()).toContain('Paperless itself')
    choose('2')
    expect(changed).toHaveBeenLastCalledWith({ location: 'source', drive: 2 })
    expect(hint()).toContain('only read this source')
    choose('current')
    expect(changed).toHaveBeenLastCalledWith({
      location: 'current',
      drive: null,
    })
    choose('1')
    expect(changed).toHaveBeenLastCalledWith(null)
  })

  it('cannot be changed for a source of somebody else', () => {
    create(target({ location: 'source', drive: 9, drive_name: 'Private' }))
    expect(select().disabled).toBe(true)
    expect(select().selectedOptions[0].text).toBe('Private')
    expect(hint()).toContain('Only users')
  })

  it('shows a removed source and lets it be replaced', () => {
    create(
      target({ location: 'source', drive_name: 'Old', source_removed: true })
    )
    expect(select().disabled).toBe(false)
    expect(select().selectedOptions[0].text).toBe('Old (removed)')
    expect(hint()).toContain('was removed')
    choose('1')
    expect(changed).toHaveBeenLastCalledWith({ location: 'source', drive: 1 })
    choose('removed')
    expect(changed).toHaveBeenLastCalledWith(null)
  })

  it('shows errors of the server', () => {
    create(null)
    fixture.componentRef.setInput('errors', { drive: ['Select a source.'] })
    fixture.detectChanges()
    expect(query('.location-error').nativeElement.textContent).toContain(
      'Select a source.'
    )
    fixture.componentRef.setInput('errors', { location: 'Invalid' })
    fixture.detectChanges()
    expect(component.error()).toBe('Invalid')
  })

  it('stays hidden without access', () => {
    create(null, 7)
    expect(query('select')).toBeNull()
    jest
      .spyOn(service, 'storagePathTargets')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    build()
    expect(query('select')).toBeNull()
  })

  it('supports the form API', () => {
    create(null)
    const touched = jest.fn()
    component.registerOnTouched(touched)
    select().dispatchEvent(new Event('blur'))
    expect(touched).toHaveBeenCalled()
    component.writeValue()
    component.setDisabledState(true)
    fixture.detectChanges()
    expect(select().disabled).toBe(true)
  })
})
