import { expect, test } from '@playwright/test'

// "Date created from file name" in the document list (#212). The documents
// come from the seeded backend, /api/sources/ is mocked.

test('previews and sets dates from file names', async ({ page }) => {
  const calls: { url: string; body: any }[] = []
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({ json: [] })
  )
  await page.route('**/api/sources/documents/indexed/', (route) =>
    route.fulfill({ json: { indexed: [], blocked_operations: [] } })
  )
  await page.route('**/api/sources/filename-dates/**', (route) => {
    const url = route.request().url()
    calls.push({ url, body: route.request().postDataJSON() })
    if (!url.endsWith('/preview/')) {
      return route.fulfill({ json: { count: 1 } })
    }
    const change = {
      document: 5,
      title: 'Bill',
      file_name: '20241226_Bill.pdf',
      old_date: '2020-01-01',
      new_date: '2024-12-26',
      changed_later: false,
      new_path: '/docs/2024/20241226_Bill.pdf',
    }
    return route.fulfill({
      json: {
        changes: [
          change,
          { ...change, document: 6, title: 'Letter', changed_later: true },
        ],
        not_permitted: 0,
        correct: 12,
        without_date: 47,
        history_known: true,
        starts_workflows: true,
        limit: 50,
      },
    })
  })

  await page.goto('/documents')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await page.getByRole('button', { name: 'All', exact: true }).click()
  await page.getByRole('button', { name: 'Actions', exact: true }).click()
  await page.locator('.dates-from-file-names').click()

  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.date-change')).toHaveCount(1)
  await expect(dialog.locator('.date-change')).toContainText('2024')
  expect(calls).toHaveLength(1)
  expect(calls[0].body).toMatchObject({ all: true })
  await dialog.locator('.include-changed').check()
  await expect(dialog.locator('.date-change')).toHaveCount(2)
  await dialog.locator('.include-changed').uncheck()

  await dialog.locator('.set-dates').click()
  await expect(dialog).toBeHidden()
  await expect(
    page.getByText('Documents with a corrected date: 1')
  ).toBeVisible()
  expect(calls[1].body).toEqual({ documents: [5], include_changed: false })
})
