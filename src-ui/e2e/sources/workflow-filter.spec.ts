import { expect, test } from '@playwright/test'

// Workflow triggers limited to a source and a source path (#206), against a
// mocked list of sources and mocked workflows.

test('limits a workflow trigger to a source and a path', async ({ page }) => {
  const saved: any[] = []
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({
      json: [
        { id: 1, name: 'Business', short_name: 'business' },
        { id: 2, name: 'NAS', short_name: 'nas' },
      ],
    })
  )
  await page.route('**/api/workflows/**', (route) => {
    if (route.request().method() === 'POST') {
      const workflow = route.request().postDataJSON()
      saved.push(workflow)
      return route.fulfill({ status: 201, json: { ...workflow, id: 1 } })
    }
    return route.fulfill({ json: { count: 0, all: [], results: [] } })
  })

  await page.goto('/workflows')
  await page.getByRole('button', { name: 'Add Workflow' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.locator('input[type=text]').first().fill('Taxes')
  await dialog.getByRole('button', { name: 'Triggers' }).click()
  await dialog.getByRole('button', { name: 'Add Trigger' }).click()
  await dialog.getByRole('button', { name: /1\. Consumption Started/ }).click()

  const drives = dialog.locator('.source-drives')
  await drives.locator('ng-select').click()
  await page.getByRole('option', { name: 'NAS' }).click()
  await dialog.locator('.source-path input').fill('/Taxes/**')
  await expect(drives).toContainText('NAS')

  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  expect(saved).toHaveLength(1)
  expect(saved[0].triggers[0]).toMatchObject({
    type: 1,
    filter_source_drives: [2],
    filter_source_path: '/Taxes/**',
  })
})
