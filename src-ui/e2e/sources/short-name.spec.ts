import { expect, test } from '@playwright/test'

// The short name of a source on the Sources page, against a mocked
// /api/sources/.

const drive = (id: number, name: string, short_name: string) => ({
  id,
  account: 1,
  account_name: 'OneDrive',
  kind: 'onedrive',
  external_id: `b!${id}`,
  root_path: '/',
  name,
  short_name,
  active: true,
  health: 'ok',
  rule_count: 0,
  ignored_count: 0,
  sync_state: null,
})

const responses: Record<string, unknown> = {
  'status/': { enabled: true, drives: [] },
  'adapters/': [],
  'accounts/': [
    {
      id: 1,
      adapter_type: 'onedrive',
      adapter_name: 'OneDrive',
      name: 'OneDrive',
      kind: 'business',
      status: 'ok',
    },
  ],
  'drives/': [
    drive(10, 'Documents (work)', 'documents-work'),
    drive(11, 'Renamed', 'original-name'),
  ],
}

test('shows and copies the short name of a source', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await page.route('**/api/sources/**', (route) => {
    const path = new URL(route.request().url()).pathname.replace(
      /^.*\/api\/sources\//,
      ''
    )
    return path in responses
      ? route.fulfill({ json: responses[path] })
      : route.fulfill({ status: 404, json: { detail: 'not mocked' } })
  })
  await page.goto('/sources')

  await expect(page.locator('.short-name-hint')).toContainText(
    'documents-work/{{ created_year }}/{{ title }}'
  )
  const renamed = page.locator('.drive', { hasText: 'Renamed' })
  await expect(renamed.locator('.drive-short-name code')).toHaveText(
    'original-name'
  )
  await renamed.getByRole('button', { name: 'Copy short name' }).click()
  await expect(renamed.getByRole('status')).toHaveText('Copied')
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    'original-name'
  )
})
