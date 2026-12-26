import { expect, test } from '@playwright/test'

// Rules of the storage paths (#214): dialog, order, documents. The documents
// come from the seeded backend, /api/sources/ and /api/storage_paths/ are
// mocked.

test('edits the rules, their order, and applies them', async ({ page }) => {
  const storagePath = (id: number, name: string) => ({
    id,
    name,
    path: `${name}/{{ title }}`,
    matching_algorithm: 6,
    match: '',
    is_insensitive: true,
    document_count: 3,
    owner: null,
    user_can_change: true,
    permissions: {
      view: { users: [], groups: [] },
      change: { users: [], groups: [] },
    },
  })
  const paths = [storagePath(5, 'Rest'), storagePath(6, 'Taxes')]
  const targets = paths.map(({ id, name, path }, position) => ({
    id,
    name,
    path,
    location: 'current',
    drive: null,
    drive_name: '',
    source_removed: false,
    review: '',
    original_path: '',
    suggested_drive: null,
    suggested_path: '',
    rule: { enabled: true, position, assignment: 'always', filter: {} },
  }))
  targets[1].rule.assignment = 'learned'
  let state = {
    mode: 'fixed',
    storage_path: null,
    assigned_by: '',
    waiting: false,
    result: null as number | null,
    result_name: '',
  }
  const calls: { url: string; body: any }[] = []

  await page.route('**/api/sources/**', (route) => {
    const request = route.request()
    const url = new URL(request.url()).pathname.replace(
      /^.*\/api\/sources\//,
      ''
    )
    const body = request.method() === 'GET' ? null : request.postDataJSON()
    if (body && !url.startsWith('documents/indexed')) calls.push({ url, body })
    if (/^documents\/\d+\/storage-path\/$/.test(url)) {
      if (body) {
        state = {
          ...state,
          mode: 'automatic',
          waiting: true,
          result: 6,
          result_name: 'Taxes',
        }
      }
      return route.fulfill({ json: state })
    }
    switch (url) {
      case 'storage-paths/':
        return route.fulfill({ json: { storage_paths: targets, drives: [] } })
      case 'storage-paths/6/':
        Object.assign(targets[1].rule, body.rule)
        return route.fulfill({ json: targets[1] })
      case 'storage-paths/order/':
        return route.fulfill({ status: 204 })
      case 'filter-options/':
        return route.fulfill({ json: [] })
      case 'documents/indexed/':
        return route.fulfill({ json: { indexed: [], blocked_operations: [] } })
      case 'storage-path-checks/preview/':
        return route.fulfill({
          json: {
            changes: [
              {
                document: 5,
                title: 'Bill',
                old_name: 'Rest',
                new_name: 'Taxes',
                assigned_by: 'learned',
                waiting: false,
              },
            ],
            set_automatic: body.include_fixed ? [5, 6] : [],
            fixed: body.include_fixed ? 0 : 1,
            unchanged: 0,
            not_permitted: 0,
          },
        })
      case 'storage-path-checks/':
        return route.fulfill({ json: { count: 2 } })
      default:
        return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    }
  })
  await page.route('**/api/storage_paths/**', (route) => {
    if (route.request().method() === 'PUT') {
      calls.push({ url: 'upstream', body: route.request().postDataJSON() })
      return route.fulfill({ json: paths[1] })
    }
    return route.fulfill({ json: { count: 2, all: [5, 6], results: paths } })
  })

  // the rule
  await page.goto('/attributes/storagepaths')
  const row = page.getByRole('row', { name: 'Taxes' })
  await expect(row).toContainText('Learned')
  await row.getByRole('button', { name: 'Edit' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.rule-unreachable')).toBeVisible()
  await expect(dialog.getByText('Matching algorithm')).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Add condition' }).click()
  await dialog.locator('[data-kind="title"]').click()
  await dialog.locator('.condition-text').fill('tax')
  await dialog.getByLabel('Always, if the filter matches').check()
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(row).toContainText('Always: Title')
  const filter = { title: { algorithm: 1, text: 'tax', insensitive: true } }
  expect(calls[0]).toEqual({
    url: 'storage-paths/6/',
    body: { rule: { enabled: true, assignment: 'always', filter } },
  })
  expect(calls[1].url).toBe('upstream')
  expect(calls[1].body).not.toHaveProperty('matching_algorithm')

  // checking the documents again is offered
  await page.getByRole('button', { name: 'Check documents again' }).click()
  await expect(dialog.locator('.path-change')).toContainText('Bill')
  await expect(dialog.locator('.stay-fixed')).toContainText('1')
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  expect(calls[2].body).toEqual({
    all: true,
    filters: {},
    include_fixed: false,
  })

  // the order
  await page.locator('.storage-path-order').click()
  await expect(dialog.locator('.entry-name')).toHaveText(['Rest', 'Taxes'])
  await expect(dialog.locator('.entry-unreachable')).toHaveCount(1)
  const handles = dialog.locator(
    '.order-entry pngx-bs-icon[name=grip-vertical]'
  )
  const from = await handles.nth(1).boundingBox()
  const to = await handles.nth(0).boundingBox()
  await page.mouse.move(from.x + 5, from.y + 5)
  await page.mouse.down()
  await page.mouse.move(to.x + 5, to.y + 15, { steps: 8 })
  await page.mouse.move(to.x + 5, to.y - 10, { steps: 8 })
  await page.mouse.up()
  await expect(dialog.locator('.entry-name')).toHaveText(['Taxes', 'Rest'])
  await expect(dialog.locator('.entry-unreachable')).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  expect(calls.at(-1)).toEqual({
    url: 'storage-paths/order/',
    body: { storage_paths: [6, 5] },
  })

  // several documents
  await page.goto('/documents')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await page.getByRole('button', { name: 'All', exact: true }).click()
  await page.getByRole('button', { name: 'Actions', exact: true }).click()
  await page.locator('.assign-storage-paths').click()
  await expect(dialog.locator('.include-fixed')).toBeChecked()
  await dialog.locator('.start-checks').click()
  await expect(dialog).toHaveCount(0)
  expect(calls.at(-1)).toEqual({
    url: 'storage-path-checks/',
    body: { documents: [5, 6], include_fixed: true },
  })

  // one document
  await page.goto('/documents/5/details')
  const status = page.locator('.document-storage-path')
  await expect(status).toContainText('Fixed')
  await status.getByRole('button', { name: 'Set to automatic' }).click()
  await expect(status).toContainText('inbox tag is removed: Taxes')
})
