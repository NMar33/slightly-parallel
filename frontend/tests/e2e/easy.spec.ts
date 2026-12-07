import { expect, test } from '@playwright/test'

test('the operator can mark and filter an easy task from the board', async ({ page, request }) => {
  const project = 'pdr-framework-dev'
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  for (const title of ['An easy board task', 'A regular board task']) {
    const made = await request.post('/api/tasks', { data: { project, title, status: 'todo', actor: 'operator' } })
    expect(made.ok(), await made.text()).toBeTruthy()
  }

  await page.goto(`/project/${project}#tasks`)
  const easy = page.getByRole('button', { name: 'Edit task: An easy board task', exact: true })
  const regular = page.getByRole('button', { name: 'Edit task: A regular board task', exact: true })
  await expect(regular).toBeVisible()
  await easy.click()
  const window = page.getByRole('dialog', { name: 'Edit task' })
  const toggle = window.getByRole('button', { name: '#easy', exact: true })
  await expect(toggle).toHaveAttribute('aria-pressed', 'false')
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-pressed', 'true')
  await window.getByRole('button', { name: 'Close', exact: true }).click()

  const filter = page.getByTitle('Show only tasks marked #easy')
  await filter.click()
  await expect(regular).toHaveCount(0)
  await expect(easy).toBeVisible()
  await easy.click()
  await expect(toggle).toHaveAttribute('aria-pressed', 'true')
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-pressed', 'false')
  await window.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(easy).toHaveCount(0)
})
