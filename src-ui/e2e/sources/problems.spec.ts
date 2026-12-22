import { expect, test } from '@playwright/test'

// Failed files of a source on the Sources page, against a mocked
// /api/sources/ that keeps the failed files in memory.

const UNSUPPORTED = 'unsupported_type'

const failedFiles = () => [
  ...Array.from({ length: 30 }, (_, i) => ({
    id: i + 1,
    path: `/Banking/Export ${String(i + 1).padStart(2, '0')}.xlsx`,
    cause: UNSUPPORTED,
    last_error: `Export ${i + 1}.xlsx: Unsupported mime type text/html`,
    attempts: 3,
    finished_at: null,
    ignorable: true,
  })),
  {
    id: 100,
    path: '/Contracts/Lease.pdf',
    cause: 'damaged',
    last_error: 'Lease.pdf: InputFileError: file is broken',
    attempts: 3,
    finished_at: null,
    ignorable: false,
  },
]

test('shows failed files by cause, retries and ignores them', async ({
  page,
}) => {
  let failed = failedFiles()
  let ignored = 0
  const take = (body: { ids?: number[]; cause?: string }) => {
    const hit = failed.filter((f) =>
      body.ids ? body.ids.includes(f.id) : f.cause === body.cause
    )
    failed = failed.filter((f) => !hit.includes(f))
    return hit.length
  }

  await page.route('**/api/sources/**', (route) => {
    const url = new URL(route.request().url())
    const path = url.pathname.replace(/^.*\/api\/sources\//, '')
    switch (path) {
      case 'status/':
        return route.fulfill({ json: { enabled: true, drives: [] } })
      case 'adapters/':
      case 'accounts/':
        return route.fulfill({ json: [] })
      case 'drives/':
        return route.fulfill({
          json: [
            {
              id: 10,
              account: 1,
              account_name: 'OneDrive',
              kind: 'onedrive',
              external_id: 'b!1',
              root_path: '/',
              name: 'Family',
              short_name: 'family',
              active: true,
              health: 'ok',
              rule_count: 0,
              ignored_count: ignored,
              sync_state: null,
              backlog: {
                pending: 0,
                processing: 0,
                failed: failed.length,
                done_last_hour: 0,
                eta_seconds: null,
              },
            },
          ],
        })
      case 'drives/10/problems/summary/': {
        const causes = [...new Set(failed.map((f) => f.cause))]
        return route.fulfill({
          json: causes.map((cause) => {
            const files = failed.filter((f) => f.cause === cause)
            return {
              cause,
              count: files.length,
              ignorable: files.filter((f) => f.ignorable).length,
            }
          }),
        })
      }
      case 'drives/10/problems/': {
        const size = Number(url.searchParams.get('page_size'))
        const start = (Number(url.searchParams.get('page')) - 1) * size
        const files = failed.filter(
          (f) => f.cause === url.searchParams.get('cause')
        )
        return route.fulfill({
          json: {
            count: files.length,
            next: null,
            previous: null,
            results: files.slice(start, start + size),
          },
        })
      }
      case 'drives/10/problems/retry/':
        return route.fulfill({
          json: { queued: take(route.request().postDataJSON()) },
        })
      case 'drives/10/problems/ignore/': {
        const count = take(route.request().postDataJSON())
        ignored += count
        return route.fulfill({ json: { ignored: count } })
      }
      default:
        return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    }
  })

  await page.goto('/sources')
  await page.getByRole('button', { name: '31 problems' }).click()
  const dialog = page.locator('ngb-modal-window')
  const unsupported = dialog.locator(`[data-cause="${UNSUPPORTED}"]`)
  const damaged = dialog.locator('[data-cause="damaged"]')

  await unsupported.locator('.toggle-group').click()
  await expect(unsupported.locator('.problem-file')).toHaveCount(25)
  await expect(unsupported.locator('.problem-error').first()).toContainText(
    'Unsupported mime type text/html'
  )
  await unsupported.getByRole('button', { name: 'Next page' }).click()
  await expect(unsupported.locator('.problem-file')).toHaveCount(5)

  // a single file
  await unsupported.locator('.retry-file').first().click()
  await expect(unsupported.locator('.group-count')).toHaveText('29')

  // the whole group, after a confirmation
  await unsupported.getByRole('button', { name: 'Ignore all' }).click()
  await expect(unsupported.locator('.confirm-question')).toHaveText(
    'Ignore all (29)?'
  )
  await unsupported.locator('.confirm-ignore').click()
  await expect(unsupported).toHaveCount(0)

  // a new version of an indexed file can only be retried
  await damaged.locator('.toggle-group').click()
  await expect(damaged.locator('.problem-version')).toBeVisible()
  await expect(damaged.locator('.ignore-file, .ignore-group')).toHaveCount(0)

  await dialog.locator('.close-problems').click()
  await expect(page.getByRole('button', { name: '1 problem' })).toBeVisible()
  await expect(page.locator('.drive-stats')).toContainText('29 ignored')
})
