import { expect, test } from '@playwright/test'

// "Find photos" on the sources page (#217), /api/sources/ is mocked.

const drive = {
  id: 10,
  account: 1,
  account_name: 'Server',
  adapter_type: 'local',
  kind: 'local',
  external_id: '/mnt/docs',
  root_path: '/',
  name: 'Family',
  short_name: 'family',
  active: true,
  mode: 'read_only',
  trash_folder: '',
  health: 'ok',
}

test('finds photos and ignores the selected ones', async ({ page }) => {
  let running = false
  let decision: any
  const photos = [1, 2, 3].map((document) => ({
    document,
    title: `IMG_${document}`,
    drive_name: 'Family',
    path: `Pictures/IMG_${document}.jpg`,
    words: 0,
  }))
  const state = () => ({
    running,
    checked: running ? 12 : 0,
    remaining: running ? 30 : 0,
    failed: 0,
    waiting: [],
    started_at: null,
    finished_at: null,
    found: { photo: running ? 3 : 0, text: 0, other: 0 },
  })
  await page.route('**/api/sources/**', (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname.split('/api/sources/')[1]
    if (path === 'photos/search/') {
      if (request.method() === 'POST') running = true
      return route.fulfill({ json: state() })
    }
    if (path === 'photos/') {
      if (request.method() === 'POST') {
        decision = request.postDataJSON()
        return route.fulfill({ json: { ignored: 2, kept: 1 } })
      }
      return route.fulfill({
        json: running
          ? { count: 3, results: photos }
          : { count: 0, results: [] },
      })
    }
    switch (path) {
      case 'status/':
        return route.fulfill({ json: { enabled: true, drives: [] } })
      case 'storage-paths/':
        return route.fulfill({ json: { storage_paths: [], drives: [] } })
      case 'drives/':
        return route.fulfill({ json: [drive] })
      case 'file-changes/summary/':
        return route.fulfill({
          json: { waiting: 0, collected: 0, merges: 0, limit: 50 },
        })
      case 'file-deletions/summary/':
        return route.fulfill({ json: { waiting: 0, failed: 0, limit: 50 } })
      default:
        return route.fulfill({ json: [] })
    }
  })
  await page.route('**/api/documents/*/thumb/', (route) =>
    route.fulfill({
      contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="3"><rect width="4" height="3" fill="steelblue"/></svg>',
    })
  )

  await page.goto('/sources')
  await page.locator('.find-photos').click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.no-photos')).toBeVisible()
  await dialog.locator('.start-search').click()
  await expect(dialog.locator('.search-running')).toContainText('12')
  await expect(dialog.locator('.found-photo')).toHaveCount(3, {
    timeout: 15000,
  })
  await dialog.locator('.select-photo').nth(1).uncheck()
  await expect(dialog.locator('.decide')).toContainText('(2)')
  await dialog.locator('.decide').click()
  await expect(
    page.getByText('Files that are ignored from now on: 2.')
  ).toBeVisible()
  expect(decision).toEqual({ ignore: [1, 3], keep: [2] })
})
