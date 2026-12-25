import { expect, test } from '@playwright/test'

// Workflow triggers "Tag Assigned" and "Tag Removed" (#207), against a mocked
// list of sources and tags and mocked workflows.

test('starts a workflow when a tag is assigned', async ({ page }) => {
  const saved: any[] = []
  await page.route('**/api/sources/filter-options/', (route) =>
    route.fulfill({
      json: [{ id: 2, name: 'NAS', short_name: 'nas' }],
    })
  )
  await page.route('**/api/tags/**', (route) =>
    route.fulfill({
      json: {
        count: 2,
        all: [1, 2],
        results: [
          { id: 1, name: 'Paid', color: '#fff', text_color: '#000' },
          { id: 2, name: 'Open', color: '#fff', text_color: '#000' },
        ],
      },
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
  await dialog.locator('input[type=text]').first().fill('Pay')
  await dialog.getByRole('button', { name: 'Triggers' }).click()
  await dialog.getByRole('button', { name: 'Add Trigger' }).click()
  await dialog.getByRole('button', { name: /1\. Consumption Started/ }).click()
  await expect(dialog.locator('.trigger-tags')).toHaveCount(0)

  await dialog.locator('ng-select').first().click()
  await page.getByRole('option', { name: 'Tag Assigned' }).click()
  const tags = dialog.locator('.trigger-tags')
  await tags.locator('ng-select').click()
  await page.getByRole('option', { name: 'Paid' }).click()
  await expect(tags).toContainText('Paid')
  await page.keyboard.press('Tab')

  // The filters of "Document Added", with source and source path
  await expect(dialog.getByText('Advanced Filters')).toBeVisible()
  await expect(dialog.getByText('Content matching algorithm')).toBeVisible()
  await dialog.locator('.source-path input').fill('/Invoices/')

  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  expect(saved).toHaveLength(1)
  expect(saved[0].triggers[0]).toMatchObject({
    type: 1001,
    trigger_tags: [1],
    filter_source_path: '/Invoices/',
  })
})
