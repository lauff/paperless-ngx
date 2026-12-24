import { expect, test } from '@playwright/test'

// Modes of sources and storage locations of storage paths (#187, #190)
// against a mocked /api/sources/ and /api/storage_paths/.

test('sets the mode of a source and the location of a storage path', async ({
  page,
}) => {
  const drive = {
    id: 10,
    account: 1,
    account_name: 'OneDrive',
    kind: 'onedrive',
    external_id: 'b!1',
    root_path: '/',
    name: 'Business',
    short_name: 'business',
    active: true,
    health: 'ok',
    mode: 'read_only',
    mode_needs_sign_in: false,
    rule_count: 0,
    ignored_count: 0,
    sync_state: null,
  }
  const storagePath = {
    id: 5,
    name: 'Invoices',
    path: 'business/Invoices/{{ title }}',
    matching_algorithm: 0,
    match: '',
    is_insensitive: true,
    document_count: 3,
    owner: null,
    user_can_change: true,
    permissions: {
      view: { users: [], groups: [] },
      change: { users: [], groups: [] },
    },
  }
  let target: Record<string, unknown> = {
    id: 5,
    name: 'Invoices',
    path: storagePath.path,
    location: 'current',
    drive: null,
    drive_name: '',
    source_removed: false,
    review: 'candidate',
    original_path: '',
    suggested_drive: 10,
    suggested_path: 'Invoices/{{ title }}',
  }
  const calls: { url: string; body: unknown }[] = []

  await page.route('**/api/sources/**', (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace(
      /^.*\/api\/sources\//,
      ''
    )
    if (request.method() === 'PATCH') {
      const body = request.postDataJSON()
      calls.push({ url: path, body })
      if (path === 'drives/10/') {
        Object.assign(drive, body, { mode_needs_sign_in: true })
        return route.fulfill({ json: drive })
      }
      storagePath.path = body.path ?? storagePath.path
      target = {
        ...target,
        ...body,
        review: '',
        drive_name: body.drive ? 'Business' : '',
      }
      return route.fulfill({ json: target })
    }
    switch (path) {
      case 'status/':
        return route.fulfill({ json: { enabled: true, drives: [] } })
      case 'adapters/':
        return route.fulfill({
          json: [
            {
              type_key: 'onedrive',
              display_name: 'OneDrive',
              capabilities: {
                interactive_auth: true,
                upload: true,
                modes: ['read_only', 'upload_only'],
                external_mode: false,
              },
            },
          ],
        })
      case 'accounts/':
        return route.fulfill({
          json: [
            {
              id: 1,
              adapter_type: 'onedrive',
              adapter_name: 'OneDrive',
              name: 'OneDrive',
              kind: 'business',
              status: 'ok',
            },
          ],
        })
      case 'drives/':
        return route.fulfill({ json: [drive] })
      case 'storage-paths/':
        return route.fulfill({
          json: {
            storage_paths: [target],
            drives: [{ id: 10, name: 'Business', mode: drive.mode }],
          },
        })
      default:
        return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    }
  })
  await page.route('**/api/storage_paths/**', (route) => {
    const request = route.request()
    if (request.method() === 'PUT') {
      calls.push({ url: 'upstream', body: request.postDataJSON().path })
      return route.fulfill({ json: storagePath })
    }
    return route.fulfill({
      json: { count: 1, all: [5], results: [storagePath] },
    })
  })

  // the mode of the source
  await page.goto('/sources')
  await expect(page.locator('.review-entry')).toContainText('Invoices')
  await page.getByLabel('Mode:').selectOption('Upload Only')
  await expect(page.locator('.mode-sign-in')).toContainText('write permission')
  expect(calls.pop()).toEqual({
    url: 'drives/10/',
    body: { mode: 'upload_only' },
  })

  // the path from before the update
  await page.getByRole('button', { name: 'Convert' }).click()
  await expect(page.locator('.storage-path-review')).toHaveCount(0)
  expect(calls.pop()).toEqual({
    url: 'storage-paths/5/',
    body: { path: 'Invoices/{{ title }}', location: 'source', drive: 10 },
  })

  // the storage path itself
  await page.goto('/attributes/storagepaths')
  const row = page.getByRole('row', { name: 'Invoices' })
  await expect(row).toContainText('Business')
  await row.getByRole('button', { name: 'Edit' }).click()
  const dialog = page.getByRole('dialog')
  const location = dialog.getByLabel('Storage location')
  await expect(location).toHaveValue('10')
  await location.selectOption('Paperless')
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(row).toContainText('Paperless')
  expect(calls).toEqual([
    {
      url: 'storage-paths/5/',
      body: {
        path: 'Invoices/{{ title }}',
        location: 'paperless',
        drive: null,
      },
    },
    { url: 'upstream', body: 'Invoices/{{ title }}' },
  ])
})
