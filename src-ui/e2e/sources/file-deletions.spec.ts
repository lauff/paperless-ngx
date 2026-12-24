import { expect, test } from '@playwright/test'

// Trash folder of a source and files of deleted documents (#194), against a
// mocked /api/sources/.

test('sets the trash folder and deletes files after a confirmation', async ({
  page,
}) => {
  const drive = {
    id: 10,
    account: 1,
    account_name: 'Server',
    adapter_type: 'local',
    kind: 'local',
    external_id: '/mnt/docs',
    root_path: '/',
    name: 'Documents',
    short_name: 'documents',
    active: true,
    mode: 'move_rename',
    trash_folder: '',
    health: 'ok',
  }
  let waiting = 60
  const calls: { url: string; body: any }[] = []

  await page.route('**/api/sources/**', (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace(
      /^.*\/api\/sources\//,
      ''
    )
    if (request.method() !== 'GET') {
      const body = request.postDataJSON()
      calls.push({ url: path, body })
      if (path === 'drives/10/') {
        Object.assign(drive, body)
        if (body.mode) drive.trash_folder = '/.paperless-trash'
        return route.fulfill({ json: drive })
      }
      waiting = 0
      return route.fulfill({ json: { count: 60 } })
    }
    switch (path) {
      case 'status/':
        return route.fulfill({ json: { enabled: true, drives: [] } })
      case 'storage-paths/':
        return route.fulfill({ json: { storage_paths: [], drives: [] } })
      case 'adapters/':
        return route.fulfill({
          json: [
            {
              type_key: 'local',
              display_name: 'Local folder',
              capabilities: {
                modes: ['read_only', 'move_rename', 'move_rename_delete'],
                trash_folder: true,
              },
            },
          ],
        })
      case 'accounts/':
        return route.fulfill({
          json: [
            { id: 1, adapter_type: 'local', name: 'Server', kind: 'other' },
          ],
        })
      case 'drives/':
        return route.fulfill({ json: [drive] })
      case 'file-changes/summary/':
        return route.fulfill({
          json: { waiting: 0, collected: 0, merges: 0, limit: 50 },
        })
      case 'file-deletions/summary/':
        return route.fulfill({ json: { waiting, failed: 0, limit: 50 } })
      default:
        return route.fulfill({ json: [] })
    }
  })

  await page.goto('/sources')
  const trash = page.locator('.drive-trash')
  await expect(trash.locator('.use-trash-folder')).not.toBeChecked()
  await page.locator('.select-mode').selectOption('move_rename_delete')
  await expect(trash.locator('.trash-folder')).toHaveValue('/.paperless-trash')
  await trash.locator('.use-trash-folder').uncheck()
  await expect(trash.locator('.trash-off')).toContainText('for good')

  const card = page.locator('.file-deletions')
  await expect(card).toContainText('60')
  await card.locator('.delete-all').click()
  await expect(page.locator('.modal-body')).toContainText('Delete 60 files?')
  await page.locator('.modal-footer .btn-danger').click()
  await expect(card).toHaveCount(0)
  expect(calls).toEqual([
    { url: 'drives/10/', body: { mode: 'move_rename_delete' } },
    { url: 'drives/10/', body: { trash_folder: '' } },
    { url: 'file-deletions/confirm/', body: { all: true } },
  ])
})
