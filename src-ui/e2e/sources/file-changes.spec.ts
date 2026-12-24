import { expect, test } from '@playwright/test'

// Large changes of files that wait for a confirmation (#191), against a mocked
// /api/sources/.

test('confirms and rejects large changes of files', async ({ page }) => {
  let changes = Array.from({ length: 30 }, (_, i) => ({
    document: i + 1,
    title: `Invoice ${i + 1}`,
    kind: 'move',
    cause: 'change',
    status: 'confirm',
    drive: 10,
    drive_name: 'Business',
    old_drive_name: 'Business',
    old_path: `/Inbox/scan ${i + 1}.pdf`,
    new_path: `/Invoices/Invoice ${i + 1}.pdf`,
    identical_file: i === 1 ? '/Invoices/copy.pdf' : null,
  }))
  const calls: { url: string; body: any }[] = []

  await page.route('**/api/sources/**', (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname.replace(/^.*\/api\/sources\//, '')
    if (request.method() === 'POST') {
      const body = request.postDataJSON()
      calls.push({ url: path, body })
      const before = changes.length
      changes = body.all
        ? []
        : changes.filter((c) => !body.documents.includes(c.document))
      return route.fulfill({ json: { count: before - changes.length } })
    }
    switch (path) {
      case 'status/':
        return route.fulfill({ json: { enabled: true, drives: [] } })
      case 'storage-paths/':
        return route.fulfill({ json: { storage_paths: [], drives: [] } })
      case 'file-changes/summary/':
        return route.fulfill({
          json: { waiting: changes.length, collected: 0, merges: 1, limit: 20 },
        })
      case 'file-changes/': {
        const start = (Number(url.searchParams.get('page')) - 1) * 25
        return route.fulfill({
          json: {
            count: changes.length,
            results: changes.slice(start, start + 25),
          },
        })
      }
      default:
        return route.fulfill({ json: [] })
    }
  })

  await page.goto('/sources')
  const card = page.locator('.file-changes')
  await expect(card).toContainText('More than 20 files')
  await expect(card.locator('.changes-count')).toHaveText('30')

  await card.locator('.toggle-changes').click()
  const rows = card.locator('.file-change')
  await expect(rows).toHaveCount(25)
  await expect(rows.first()).toContainText('/Inbox/scan 1.pdf')
  await expect(rows.first()).toContainText('/Invoices/Invoice 1.pdf')
  await expect(rows.nth(1)).toContainText('/Invoices/copy.pdf')
  await card.locator('.changes-next').click()
  await expect(rows).toHaveCount(5)
  await card.locator('.changes-prev').click()

  await rows.first().locator('.reject-change').click()
  await expect(card.locator('.changes-count')).toHaveText('29')
  await card.locator('.confirm-all').click()
  await expect(page.locator('.modal-body')).toContainText(
    'Rename or move 29 files?'
  )
  await page.locator('.modal-footer .btn-primary').click()
  await expect(card).toHaveCount(0)
  expect(calls).toEqual([
    { url: 'file-changes/reject/', body: { documents: [1] } },
    { url: 'file-changes/confirm/', body: { all: true } },
  ])
})
