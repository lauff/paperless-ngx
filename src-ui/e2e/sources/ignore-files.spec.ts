import { expect, test } from '@playwright/test'

// "Ignore files" in the document list (#216). The documents come from the
// seeded backend, /api/sources/ is mocked.

test('ignores the files of selected documents', async ({ page }) => {
  const calls: { url: string; body: any }[] = []
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({ json: [] })
  )
  await page.route('**/api/sources/documents/indexed/', (route) =>
    route.fulfill({
      json: { indexed: [], blocked_operations: [], can_ignore_files: true },
    })
  )
  await page.route('**/api/sources/ignore-files/**', (route) => {
    const url = route.request().url()
    calls.push({ url, body: route.request().postDataJSON() })
    return route.fulfill({
      json: url.endsWith('/preview/')
        ? {
            documents: [5, 6],
            not_in_source: 59,
            busy: 0,
            not_permitted: 0,
            trash_days: 30,
          }
        : { count: 2 },
    })
  })

  await page.goto('/documents')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await page.getByRole('button', { name: 'All', exact: true }).click()
  await page.getByRole('button', { name: 'Actions', exact: true }).click()
  await page.locator('.ignore-files').click()

  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.ignore-count')).toContainText('2')
  await expect(dialog.locator('.not-in-source')).toContainText('59')
  expect(calls).toHaveLength(1)
  expect(calls[0].body).toMatchObject({ all: true })

  await dialog.locator('.start-ignoring').click()
  await expect(dialog).toBeHidden()
  await expect(
    page.getByText('Files that are ignored from now on: 2.')
  ).toBeVisible()
  expect(calls[1].body).toEqual({ documents: [5, 6] })
  await expect(page.locator('pngx-bulk-editor')).toBeHidden()
})
