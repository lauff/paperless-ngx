import { expect, Page, test } from '@playwright/test'

// Pairing a Windows PC and enabling one of its folders, against a mocked
// /api/sources/ that simulates the agent: the pairing code is "used" once the
// test says so, and the paired PC then reports two shared folders.

const caps = {
  push_notifications: true,
  stable_ids: true,
  upload: false,
  streaming: true,
  preview: false,
  interactive_auth: false,
}

function share(id: number, name: string, extra: object = {}) {
  return {
    id,
    device: 1,
    share_id: `s-${id}`,
    name,
    native_root: `D:\\${name}`,
    file_system: 'NTFS',
    uploads_allowed: false,
    mode: 'read_only',
    state: 'pending',
    present: true,
    drive: null,
    drive_name: null,
    drive_active: null,
    first_seen: '2026-12-20T10:00:00Z',
    last_reported: '2026-12-20T10:00:00Z',
    ...extra,
  }
}

class SimulatedAgent {
  paired = false
  shares = [
    share(20, 'Documents'),
    share(21, 'Scans', { uploads_allowed: true, mode: 'upload_only' }),
  ]
  enabled: number[] = []
  enableBodies: unknown[] = []

  devices() {
    if (!this.paired) return []
    return [
      {
        id: 1,
        account: 5,
        owner: 1,
        name: 'Office PC',
        device_id: 'dev-1',
        hostname: 'OFFICE',
        os: 'Windows 11',
        agent_version: '1.0.0',
        protocol_version: 1,
        update_required: false,
        status: 'online',
        online: true,
        paused: false,
        last_seen: '2026-12-20T10:00:00Z',
        connected_since: '2026-12-20T10:00:00Z',
        stats: {},
        revoked: null,
        created: '2026-12-20T10:00:00Z',
        shares: this.shares,
      },
    ]
  }

  async install(page: Page) {
    await page.route('**/api/sources/**', async (route) => {
      const url = new URL(route.request().url())
      const path = url.pathname.replace(/^.*\/api\/sources\//, '')
      const method = route.request().method()
      const json = (body: unknown, status = 200) =>
        route.fulfill({ status, json: body })

      if (path === 'status/') return json({ enabled: true, drives: [] })
      if (path === 'adapters/')
        return json([
          {
            type_key: 'windows_agent',
            display_name: 'Windows PC',
            capabilities: caps,
          },
        ])
      if (path === 'accounts/') return json([])
      if (path === 'drives/')
        return json(
          this.enabled.map((id) => ({
            id: 100 + id,
            account: 5,
            account_name: 'Office PC',
            kind: 'other',
            external_id: `s-${id}`,
            root_path: '/',
            name: 'Documents',
            active: true,
            health: 'never',
            rule_count: 0,
            ignored_count: 0,
            sync_state: null,
          }))
        )
      if (path === 'agent/pairing-codes/' && method === 'POST')
        return json(
          {
            id: 7,
            code: 'ABCD-EFGH',
            pair_url: `${url.origin}/#pair=ABCD-EFGH`,
            expires: new Date(Date.now() + 10 * 60 * 1000).toISOString(),
            used: null,
            device: null,
          },
          201
        )
      if (path === 'agent/pairing-codes/7/')
        return json({
          id: 7,
          expires: new Date(Date.now() + 10 * 60 * 1000).toISOString(),
          used: this.paired ? '2026-12-20T10:00:00Z' : null,
          device: this.paired ? 1 : null,
        })
      if (path === 'agent/devices/') return json(this.devices())
      const enable = path.match(/^agent\/shares\/(\d+)\/enable\/$/)
      if (enable) {
        const id = Number(enable[1])
        this.enableBodies.push(route.request().postDataJSON())
        this.enabled.push(id)
        this.shares = this.shares.map((s) =>
          s.id === id
            ? { ...s, state: 'enabled', drive: 100 + id, drive_name: s.name }
            : s
        )
        return json({
          id: 100 + id,
          account: 5,
          kind: 'other',
          external_id: `s-${id}`,
          root_path: '/',
          name: 'Documents',
        })
      }
      if (path === 'drives/default-rules/')
        return json([{ kind: 'include', expression: '*.pdf', comment: '' }])
      if (path === 'drives/preview/')
        return json(
          {
            detail: 'This source type cannot show a preview.',
            code: 'preview_not_supported',
          },
          400
        )
      const drive = path.match(/^drives\/(\d+)\/$/)
      if (drive)
        return json({
          id: Number(drive[1]),
          account: 5,
          kind: 'other',
          external_id: 's-1',
          root_path: '/',
          name: 'Documents',
        })
      if (path.match(/^drives\/\d+\/rules\/$/)) return json([])
      if (path.startsWith('ignored/'))
        return json({ count: 0, next: null, previous: null, results: [] })
      return route.fulfill({ status: 404, json: { detail: 'not mocked' } })
    })
  }
}

test('pairs a Windows PC and indexes one of its folders', async ({ page }) => {
  const agent = new SimulatedAgent()
  await agent.install(page)
  await page.goto('/sources')

  await expect(page.getByText('No PC paired yet.')).toBeVisible()
  await page.getByRole('button', { name: 'Add Windows PC' }).click()

  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.pairing-code')).toHaveText('ABCD-EFGH')
  await expect(dialog.locator('.pair-url')).toHaveValue(/#pair=ABCD-EFGH$/)
  await expect(dialog.getByText('Waiting for the PC…')).toBeVisible()

  // the agent on the PC uses the code
  agent.paired = true
  await expect(dialog.locator('.pairing-done')).toBeVisible({ timeout: 10000 })
  await dialog.getByRole('button', { name: 'Done' }).click()

  const device = page.locator('.device')
  await expect(device).toContainText('Office PC')
  await expect(device.locator('.device-status')).toHaveText('Online')
  await expect(device.locator('.share')).toHaveCount(2)
  await expect(
    device.locator('.share', { hasText: 'Scans' }).locator('.share-mode')
  ).toBeVisible()

  await device
    .locator('.share', { hasText: 'Documents' })
    .getByRole('button', { name: 'Index' })
    .click()
  // include/exclude rules are chosen before the folder is indexed
  const enableDialog = page.getByRole('dialog')
  await expect(enableDialog).toContainText('Index folder')
  await expect(enableDialog).toContainText('D:\\Documents')
  await expect(enableDialog.locator('.rule-expression')).toHaveValue('*.pdf')
  await expect(enableDialog).toContainText('cannot show a preview')
  await enableDialog
    .locator('[data-kind="exclude"]')
    .getByRole('button', { name: 'Add rule' })
    .click()
  await enableDialog
    .locator('.rule-expression')
    .nth(1)
    .fill('D:\\Documents\\Tmp\\')
  expect(agent.enabled).toEqual([])
  await enableDialog.getByRole('button', { name: 'Index', exact: true }).click()
  await expect(enableDialog).toHaveCount(0)
  expect(agent.enableBodies).toEqual([
    {
      rules: [
        { kind: 'include', expression: '*.pdf', comment: '' },
        { kind: 'exclude', expression: 'D:\\Documents\\Tmp\\', comment: '' },
      ],
    },
  ])
  const documents = device.locator('.share', { hasText: 'Documents' })
  await expect(documents.locator('.share-state')).toHaveText('Indexed')

  // the rules stay editable from the Windows PCs card
  await documents.getByRole('button', { name: 'Rules' }).click()
  const rules = page.getByRole('dialog')
  await expect(rules).toContainText('Rules of Documents')
  await rules.getByRole('button', { name: 'Close' }).first().click()
  await expect(rules).toHaveCount(0)
  await expect(page.locator('.drive')).toContainText('Documents')
})
