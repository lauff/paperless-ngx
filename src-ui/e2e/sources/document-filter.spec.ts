import { expect, test } from '@playwright/test'

// The document list's "Source" (#142) and "Source path" (#169) filters. The drive list is mocked; the
// documents come from the seeded backend, which has no indexed documents, so
// every drive filter matches nothing and "Not indexed" matches everything.

const drives = [
  {
    id: 901,
    name: 'Business OneDrive',
    short_name: 'business',
    kind: 'onedrive',
    account_name: 'Work',
    document_count: 0,
  },
  {
    id: 902,
    name: 'Scans',
    short_name: 'scans',
    kind: 'local',
    account_name: 'NAS',
    document_count: 0,
  },
]

test.beforeEach(async ({ page }) => {
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({ json: drives })
  )
})

test('filters the document list by source', async ({ page }) => {
  await page.goto('/documents')
  const list = page.locator('pngx-document-list')
  await expect(list).toHaveText(/61 documents/)

  await page.getByRole('button', { name: 'Source', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Business OneDrive' }).click()
  await expect(page).toHaveURL(/source_drive__id__in=901/)
  await expect(list).toHaveText(/0 documents|no documents/i)

  // in one of two sources
  await page.getByRole('menuitem', { name: 'Scans' }).click()
  await expect(page).toHaveURL(/source_drive__id__in=(?:901,902|902,901)/)

  // in neither of them
  await page
    .locator('pngx-filter-editor')
    .getByTitle('Source', { exact: true })
    .getByText('Exclude')
    .click()
  await expect(page).toHaveURL(/source_drive__id__none=(?:901,902|902,901)/)
  await expect(list).toHaveText(/61 documents/)

  await page.getByRole('button', { name: 'Reset filters' }).first().click()
  await expect(list).toHaveText(/61 documents/)

  await page.getByRole('button', { name: 'Source', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Not indexed' }).click()
  await expect(page).toHaveURL(/is_indexed=0/)
  await expect(list).toHaveText(/61 documents/)
})

test('restores the source filter from the URL', async ({ page }) => {
  await page.goto('/documents?source_drive__id__none=902')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await expect(
    page.locator('pngx-filter-editor').getByTitle('Source', { exact: true })
  ).toContainText('1')
  await expect(page).toHaveURL(/source_drive__id__none=902/)
})

test('hides the filter without sources', async ({ page }) => {
  await page.unroute('**/api/sources/filter-options/')
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({ json: [] })
  )
  await page.goto('/documents')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await expect(
    page.getByRole('button', { name: 'Source', exact: true })
  ).toHaveCount(0)
})

test('filters the document list by source path', async ({ page }) => {
  await page.goto('/documents')
  const list = page.locator('pngx-document-list')
  await expect(list).toHaveText(/61 documents/)

  await page.getByRole('button', { name: 'Source path' }).click()
  const input = page.getByPlaceholder('Path contains')
  await expect(input).toBeFocused()
  await input.fill('/business/**/mz23/')
  await expect(page).toHaveURL(/source_path=/)
  await expect(list).toHaveText(/0 documents|no documents/i)

  await page.reload()
  await page.getByRole('button', { name: 'Source path' }).click()
  await expect(input).toHaveValue('/business/**/mz23/')

  await page.getByRole('button', { name: 'Reset filters' }).first().click()
  await expect(list).toHaveText(/61 documents/)
  await expect(page).not.toHaveURL(/source_path=/)
})
