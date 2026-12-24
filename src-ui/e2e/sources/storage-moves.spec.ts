import { expect, test } from '@playwright/test'

// "Move to storage path" in the document list (#195). The documents come from
// the seeded backend, /api/sources/ is mocked.

test('previews and starts moving files to their storage path', async ({
  page,
}) => {
  const calls: { url: string; body: any }[] = []
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({ json: [] })
  )
  await page.route('**/api/sources/documents/indexed/', (route) =>
    route.fulfill({
      json: { indexed: [], blocked_operations: [], can_move_files: true },
    })
  )
  await page.route('**/api/sources/storage-moves/**', (route) => {
    const url = route.request().url()
    calls.push({ url, body: route.request().postDataJSON() })
    if (!url.endsWith('/preview/')) {
      return route.fulfill({ json: { count: 1, needs_confirmation: false } })
    }
    return route.fulfill({
      json: {
        moves: [
          {
            document: 5,
            title: 'Bill',
            kind: 'move',
            drive_name: 'Business',
            old_drive_name: 'Business',
            old_path: '/scan.pdf',
            new_path: '/Bills/Bill.pdf',
            waiting: false,
            identical_file: null,
          },
        ],
        refused: [
          {
            document: 6,
            title: 'Letter',
            path: '/letter.pdf',
            reason: 'The document has no storage path.',
          },
        ],
        in_place: 1,
        needs_confirmation: false,
      },
    })
  })

  await page.goto('/documents')
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
  await page.getByRole('button', { name: 'All', exact: true }).click()
  await page.getByRole('button', { name: 'Actions', exact: true }).click()
  await page.locator('.move-to-storage-path').click()

  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.planned-move')).toContainText('/Bills/Bill.pdf')
  await expect(dialog.locator('.refused-file')).toContainText('no storage path')
  expect(calls).toHaveLength(1)
  expect(calls[0].body).toMatchObject({ all: true })

  await dialog.locator('.start-moves').click()
  await expect(dialog).toBeHidden()
  await expect(page.getByText('Files that are being moved: 1')).toBeVisible()
  expect(calls[1].body).toEqual({ documents: [5] })
})
