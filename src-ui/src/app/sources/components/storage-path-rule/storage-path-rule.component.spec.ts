import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { of, throwError } from 'rxjs'
import { CorrespondentService } from 'src/app/services/rest/correspondent.service'
import { DocumentTypeService } from 'src/app/services/rest/document-type.service'
import { UserService } from 'src/app/services/rest/user.service'
import { StoragePathRule } from '../../data/storage-path-rule'
import { SourcesService } from '../../services/sources.service'
import { StoragePathRuleComponent } from './storage-path-rule.component'

const text = (value: string) => ({
  algorithm: 1,
  text: value,
  insensitive: true,
})

describe('StoragePathRuleComponent', () => {
  let fixture: ComponentFixture<StoragePathRuleComponent>
  let component: StoragePathRuleComponent
  let changed: jest.Mock
  let users: jest.SpyInstance

  const element = () => fixture.nativeElement as HTMLElement
  const query = <T extends HTMLElement>(css: string) =>
    element().querySelector<T>(css)
  const kinds = () =>
    [...element().querySelectorAll<HTMLElement>('.rule-condition')].map(
      (line) => line.dataset.kind
    )
  const last = () => changed.mock.calls.at(-1)[0]

  function create(
    rule: Partial<StoragePathRule> | null,
    others: object[] = []
  ) {
    const target = rule && {
      id: 5,
      rule: {
        enabled: true,
        position: 1,
        assignment: 'always',
        filter: {},
        ...rule,
      },
    }
    jest
      .spyOn(TestBed.inject(SourcesService), 'storagePathTargets')
      .mockReturnValue(
        of({
          storage_paths: [...(target ? [target] : []), ...others],
          drives: [],
        } as any)
      )
    build(rule ? 5 : undefined)
  }

  function build(id?: number) {
    fixture = TestBed.createComponent(StoragePathRuleComponent)
    component = fixture.componentInstance
    fixture.componentRef.setInput('storagePathId', id)
    changed = jest.fn()
    component.registerOnChange(changed)
    fixture.detectChanges()
  }

  function add(kind: string) {
    query<HTMLButtonElement>('.add-condition').click()
    fixture.detectChanges()
    query<HTMLButtonElement>(`[ngbDropdownItem][data-kind="${kind}"]`).click()
    fixture.detectChanges()
  }

  function set(css: string, value: string, event = 'change') {
    const input = query<HTMLInputElement>(css)
    input.value = value
    input.dispatchEvent(new Event(event))
    fixture.detectChanges()
  }

  function check(css: string, checked = true) {
    const input = query<HTMLInputElement>(css)
    input.checked = checked
    input.dispatchEvent(new Event('change'))
    fixture.detectChanges()
  }

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [StoragePathRuleComponent],
      providers: [
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    const list = (results: object[]) => of({ results } as any)
    jest
      .spyOn(TestBed.inject(CorrespondentService), 'listAll')
      .mockReturnValue(list([{ id: 1, name: 'ACME' }]))
    jest
      .spyOn(TestBed.inject(DocumentTypeService), 'listAll')
      .mockReturnValue(list([{ id: 2, name: 'Invoice' }]))
    users = jest
      .spyOn(TestBed.inject(UserService), 'listAll')
      .mockReturnValue(list([{ id: 3, username: 'jane' }]))
  })

  it('a new storage path is learned, for every document', () => {
    create(null)
    expect(query<HTMLInputElement>('.rule-enabled').checked).toBe(true)
    expect(query<HTMLInputElement>('.rule-learned').checked).toBe(true)
    expect(last()).toEqual({
      enabled: true,
      assignment: 'learned',
      filter: {},
    })
    check('.rule-always')
    expect(query('.rule-catch-all')).not.toBeNull()
    expect(last().assignment).toBe('always')
    add('title')
    expect(query('.rule-catch-all')).toBeNull()
  })

  it('shows a rule and reports nothing until it is changed', () => {
    create({
      filter: {
        content: text('tax'),
        document_types: { match: 'any', ids: [2] },
        owners: { match: 'none', ids: [3] },
        tags: { any: [7], none: [8] },
        created: { from: '2024-01-01' },
        custom_fields: '["AND",[[1,"exists",true]]]',
      },
    })
    expect(kinds()).toEqual([
      'content',
      'document_types',
      'tags_any',
      'tags_none',
      'created',
      'owners',
      'custom_fields',
    ])
    expect(changed.mock.calls).toEqual([[{}]])
    expect(component.items()).toEqual({
      document_types: [{ id: 2, name: 'Invoice' }],
      owners: [{ id: 3, name: 'jane' }],
    })
    query<HTMLButtonElement>('[data-kind="content"] .remove-condition').click()
    fixture.detectChanges()
    expect(last()).toEqual({
      enabled: true,
      assignment: 'always',
      filter: {
        document_types: { match: 'any', ids: [2] },
        owners: { match: 'none', ids: [3] },
        tags: { any: [7], none: [8] },
        created: { from: '2024-01-01' },
        custom_fields: '["AND",[[1,"exists",true]]]',
      },
    })
  })

  it('edits texts, objects and dates', () => {
    create({})
    add('filename')
    set('.condition-text', 'invoice', 'input')
    set('.condition-algorithm', '4')
    check('.condition-insensitive', false)
    add('correspondents')
    set('.condition-match', 'none')
    component.patchValue(component.conditions()[1], { ids: [1] })
    add('created')
    set('.condition-from', '2024-01-01')
    set('.condition-to', '2024-12-31')
    add('tags_all')
    component.setValue('tags_all', [7])
    expect(last().filter).toEqual({
      filename: { algorithm: 4, text: 'invoice', insensitive: false },
      correspondents: { match: 'none', ids: [1] },
      created: { from: '2024-01-01', to: '2024-12-31' },
      tags: { all: [7] },
    })
    set('[data-kind="correspondents"] .condition-match', 'empty')
    expect(query('[data-kind="correspondents"] pngx-input-select')).toBeNull()
  })

  it('edits a query for custom fields', () => {
    create({})
    add('custom_fields')
    const query = component.conditions()[0].query
    expect(last().filter).toEqual({ custom_fields: '' })
    const atom = query.queries[0].value[0] as any
    atom.field = 1
    atom.value = 'true'
    query.changed.next(query)
    expect(JSON.parse(last().filter.custom_fields)).toEqual([
      'OR',
      [[1, 'exists', 'true']],
    ])
  })

  it('only drops incomplete conditions while it is off', () => {
    create({})
    add('tags_any')
    expect(last().filter).toEqual({ tags: { any: [] } })
    check('.rule-enabled', false)
    expect(query('.rule-off')).not.toBeNull()
    expect(last()).toEqual({
      enabled: false,
      assignment: 'always',
      filter: {},
    })
    check('.rule-enabled')
    expect(kinds()).toEqual(['tags_any'])
  })

  it('shows errors of the server at the incomplete condition', () => {
    create({})
    add('title')
    add('owners')
    add('created')
    expect(query('.condition-incomplete')).toBeNull()
    fixture.componentRef.setInput('errors', {
      rule: {
        filter: {
          title: { text: ['May not be blank.'] },
          owners: { ids: ['Select at least one.'] },
        },
      },
    })
    fixture.detectChanges()
    expect(element().querySelectorAll('.condition-incomplete').length).toBe(3)
    expect(query('.rule-error')).toBeNull()
    for (const kind of ['owners', 'created']) component.remove(kind as any)
    set('.condition-text', '(', 'input')
    fixture.componentRef.setInput('errors', {
      rule: { filter: { title: { text: ['Invalid.'], x: 'Invalid.' } } },
    })
    fixture.detectChanges()
    expect(query('.condition-incomplete')).toBeNull()
    expect(
      [...element().querySelectorAll('.rule-error')].map((e) => e.textContent)
    ).toEqual(['Invalid.'])
  })

  it('warns if a rule above matches every document', () => {
    const above = {
      id: 1,
      rule: { enabled: true, position: 0, assignment: 'always', filter: {} },
    }
    create({ filter: { title: text('x') } }, [above])
    expect(query('.rule-unreachable')).not.toBeNull()
  })

  it('stays hidden without access', () => {
    jest
      .spyOn(TestBed.inject(SourcesService), 'storagePathTargets')
      .mockReturnValue(throwError(() => ({ status: 403 })))
    build(5)
    expect(query('.storage-path-rule')).toBeNull()
    expect(changed).not.toHaveBeenCalled()
    create(null, [{ id: 6 }])
    fixture = undefined
    jest
      .spyOn(TestBed.inject(SourcesService), 'storagePathTargets')
      .mockReturnValue(of({ storage_paths: [{ id: 5 }], drives: [] } as any))
    build(5)
    expect(query('.storage-path-rule')).toBeNull()
  })

  it('works without the users, and supports the form API', () => {
    users.mockReturnValue(throwError(() => ({ status: 403 })))
    create({ filter: { owners: { match: 'any', ids: [3] } } })
    expect(component.items().owners).toBeUndefined()
    const touched = jest.fn()
    component.registerOnTouched(touched)
    query('.rule-enabled').dispatchEvent(new Event('blur'))
    expect(touched).toHaveBeenCalled()
    component.writeValue()
    component.setDisabledState(true)
    fixture.detectChanges()
    expect(query<HTMLInputElement>('.rule-enabled').disabled).toBe(true)
  })
})
