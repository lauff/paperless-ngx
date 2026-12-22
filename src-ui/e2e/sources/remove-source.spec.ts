import { expect, Page, test } from '@playwright/test'

// Removing a source together with its documents, against a mocked
// /api/sources/: the removal runs "in the background" until the test ends it.

class Server {
  drives = [this.drive(10, 'Invoices'), this.drive(11, 'Archive')]
  deletes: string[] = []

  drive(id: number, name: string) {
    return {
      id,
      account: 1,
      account_name: 'Server',
      kind: 'local',
      external_id: `/mnt/${name}`,
      root_path: '/',
      name,
      short_name: name.toLowerCase(),
      active: true,
      health: 'ok',
      rule_count: 0,
      ignored_count: 0,
      sync_state: null,
    }
  }

  async install(page: Page) {
    await page.route('**/api/sources/**', async (route) => {
      const url = new URL(route.request().url())
      const path = url.pathname.replace(/^.*\/api\/sources\//, '')
      const json = (body: unknown, status = 200) =>
        route.fulfill({ status, json: body })

      if (path === 'status/') return json({ enabled: true, drives: [] })
      if (path === 'adapters/') return json([])
      if (path === 'accounts/')
        return json([
          {
            id: 1,
            adapter_type: 'local',
            adapter_name: 'Local folder',
            name: 'Server',
            kind: 'other',
            status: 'ok',
          },
        ])
      if (path === 'drives/') return json(this.drives)
      if (path === 'drives/10/removal/')
        return json({
          documents_only_here: 128,
          documents_elsewhere: 3,
          documents_stored: 0,
          can_delete_documents: true,
        })
      if (path === 'drives/10/' && route.request().method() === 'DELETE') {
        this.deletes.push(url.search)
        this.drives = this.drives.map((d) =>
          d.id === 10 ? { ...d, active: false, health: 'removing' } : d
        )
        return json({ status: 'removing' }, 202)
      }
      return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    })
  }
}

test('removes a source together with its documents', async ({ page }) => {
  const server = new Server()
  await server.install(page)
  await page.goto('/sources')

  const invoices = page.locator('.drive', { hasText: 'Invoices' })
  await invoices.locator('.delete-drive').click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('Remove "Invoices" from Paperless?')
  await expect(dialog.locator('.only-here')).toContainText('128')
  await expect(dialog.locator('.kept')).toContainText('3')
  const option = dialog.getByRole('checkbox', {
    name: 'Also delete the documents that exist only there',
  })
  await expect(option).not.toBeChecked()

  // cancelling removes nothing
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await expect(dialog).toHaveCount(0)
  expect(server.deletes).toEqual([])

  await invoices.locator('.delete-drive').click()
  await option.check()
  await expect(dialog.locator('.delete-hint')).toContainText('trash')
  await dialog
    .getByRole('button', { name: 'Remove and delete documents' })
    .click()
  await expect(dialog).toHaveCount(0)
  expect(server.deletes).toEqual(['?delete_documents=true'])

  await expect(invoices.locator('.drive-health')).toHaveText('Being removed')
  await expect(invoices.locator('.edit-rules')).toBeDisabled()

  // the background task finishes: the page notices without a reload
  server.drives = server.drives.filter((d) => d.id !== 10)
  await expect(invoices).toHaveCount(0, { timeout: 10000 })
  await expect(page.locator('.drive')).toHaveCount(1)
})
