import { expect, Page, test } from '@playwright/test'

// Owner and permissions of sources (#179) against a mocked /api/sources/;
// users and groups come from the seeded backend.

const noGrants = { users: [], groups: [] }

class Server {
  account = this.permissions({ owner: 2, confirmed: false })
  drive = this.permissions({ owner: 2, inherit: true })
  patches: { path: string; body: any }[] = []

  constructor(private readonly admin: boolean) {}

  private permissions(changes: object) {
    return {
      owner: null,
      permissions: { view: noGrants, change: noGrants },
      confirmed: true,
      can_change_owner: true,
      can_apply: true,
      documents: 120,
      documents_without_owner: 100,
      ...changes,
    }
  }

  async install(page: Page) {
    await page.route('**/api/ui_settings/', async (route) => {
      if (this.admin || route.request().method() !== 'GET') {
        return route.continue()
      }
      const response = await route.fetch()
      const body = await response.json()
      body.user.is_staff = false
      body.user.is_superuser = false
      return route.fulfill({ response, json: body })
    })
    await page.route('**/api/sources/**', (route) => {
      const path = new URL(route.request().url()).pathname.replace(
        /^.*\/api\/sources\//,
        ''
      )
      const json = (body: unknown) => route.fulfill({ json: body })
      const owner = {
        owner: 2,
        owner_name: 'markus',
        permissions_confirmed: this.account.confirmed,
      }
      if (path === 'status/')
        return json({ enabled: true, has_sources: true, drives: [] })
      if (path === 'adapters/' && this.admin) return json([])
      if (path === 'accounts/')
        return json([
          {
            id: 1,
            adapter_type: 'onedrive',
            adapter_name: 'OneDrive',
            name: 'Business',
            kind: 'business',
            status: 'ok',
            ...owner,
          },
        ])
      if (path === 'drives/')
        return json([
          {
            id: 10,
            account: 1,
            account_name: 'Business',
            kind: 'onedrive',
            external_id: 'x',
            root_path: '/',
            name: 'Invoices',
            short_name: 'invoices',
            active: true,
            health: 'ok',
            sync_state: null,
            inherit_permissions: this.drive['inherit'],
            ...owner,
          },
        ])
      const match = path.match(/^(account|drive)s\/\d+\/permissions\/$/)
      if (match) {
        if (route.request().method() === 'PATCH') {
          const body = route.request().postDataJSON()
          this.patches.push({ path, body })
          if (match[1] === 'account') this.account.confirmed = true
          else this.drive['inherit'] = body.inherit
        }
        return json({
          ...(match[1] === 'account' ? this.account : this.drive),
          can_change_owner: this.admin,
        })
      }
      return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    })
  }
}

test('an admin confirms an account and applies it to documents', async ({
  page,
}) => {
  const server = new Server(true)
  await server.install(page)
  await page.goto('/sources')

  const account = page.locator('.accounts li', { hasText: 'Business' })
  await expect(account).toContainText('not confirmed yet')
  await account.getByRole('button', { name: 'Permissions' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.unconfirmed')).toBeVisible()
  await expect(dialog.locator('.apply-counts')).toContainText('100')
  await expect(dialog.locator('pngx-permissions-form')).toContainText('Owner')
  await dialog
    .getByRole('checkbox', { name: 'Also apply to existing documents' })
    .check()
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  expect(server.patches).toEqual([
    {
      path: 'accounts/1/permissions/',
      body: {
        owner: 2,
        set_permissions: { view: noGrants, change: noGrants },
        apply_to_documents: true,
      },
    },
  ])
  await expect(account).toContainText('Owner: markus')
})

test('an owner without admin rights changes only permissions', async ({
  page,
}) => {
  const server = new Server(false)
  server.account.confirmed = true
  await server.install(page)
  await page.goto('/dashboard')
  await page.getByRole('link', { name: 'Sources' }).click()

  await expect(page.locator('.own-accounts li')).toHaveCount(1)
  await expect(page.getByRole('button', { name: 'Add source' })).toHaveCount(0)
  await page.locator('.own-drives .drive-permissions').click()
  const dialog = page.getByRole('dialog')
  const inherit = dialog.getByRole('checkbox', { name: 'Same as the account' })
  await expect(inherit).toBeChecked()
  await expect(dialog.locator('pngx-permissions-form')).toHaveCount(0)
  await inherit.uncheck()
  await expect(dialog.locator('.owner-fixed')).toBeVisible()
  await expect(dialog.locator('ng-select').first()).toHaveClass(
    /ng-select-disabled/
  )
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  expect(server.patches[0].body).toEqual({
    inherit: false,
    set_permissions: { view: noGrants, change: noGrants },
    apply_to_documents: false,
  })
})
