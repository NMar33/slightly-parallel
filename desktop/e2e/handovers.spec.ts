import type { APIRequestContext, Page } from '@playwright/test'

import { expect, expectLine, PROJECT, ready, test, typeLine, WINDOWS } from './fixtures'

const REPORTER = 'agent-genesis-2608-01'
const AGENT_HEADERS = { 'X-SP-Via': 'mcp' }

/** A task of the operator's that an agent reported done: it waits in the Control Center's To accept column. */
async function reportedTask(api: APIRequestContext, title: string, status: string, summary: string, handover?: Record<string, string>): Promise<string> {
  const created = await api.post('/api/tasks', { data: {
    project: PROJECT, title, status, agent_id: 'operator',
    created_date: '2611-29', created_time: '12:34',
  } })
  expect(created.ok(), await created.text()).toBeTruthy()
  const task = String((await created.json()).metadata.id)
  const reported = await api.post('/api/tasks/' + task + '/report', { headers: AGENT_HEADERS, data: {
    agent_id: REPORTER, summary, ...(handover ? { handover } : {}),
  } })
  expect(reported.ok(), await reported.text()).toBeTruthy()
  return task
}

async function statusOf(api: APIRequestContext, task: string): Promise<string> {
  const response = await api.get('/api/tasks/' + task)
  expect(response.ok(), await response.text()).toBeTruthy()
  return String((await response.json()).metadata.status)
}

const cardOf = (page: Page, task: string) => page.locator(`[data-card="${task}"]`)

test('Handovers is a third Aqua space: the Control Center grid, a task window over it, Accept, and back to the same terminal', async ({ server, win }) => {
  const { app, page } = win
  await ready(page)
  const task = await reportedTask(server.api, 'Desktop handover', 'doing', 'Reader checked', {
    done: 'This is the report body.', not_promised: 'Board changes.', questions: 'Can you read it?',
  })

  await typeLine(page, WINDOWS ? "$desk_marker = 'terminal-still-open'" : 'desk_marker=terminal-still-open')
  await page.getByRole('button', { name: 'Handovers', exact: true }).click()

  // The grid: three phases across, read from /api/control-center.
  const grid = page.getByRole('grid', { name: 'Control Center' })
  await expect(grid).toBeVisible()
  await expect(grid.getByRole('columnheader')).toHaveCount(3)
  for (const phase of ['To launch', 'Doing', 'To accept']) {
    await expect(grid.getByRole('columnheader').filter({ hasText: phase }).first()).toBeVisible()
  }
  const card = cardOf(page, task)
  await expect(card).toBeVisible()
  await expect(card).toHaveAttribute('data-stage', 'to_accept')
  await expect(page.locator('[data-cell^="to_accept:"]').filter({ has: card })).toHaveCount(1)

  // The task's chip opens the three-tab window over the grid, on Review.
  await card.locator(`[data-chip="${task}"]`).click()
  const opened = page.locator(`[data-window="${task}"]`)
  await expect(opened).toBeVisible()
  await expect(opened).toHaveAttribute('data-tab', 'review')
  await expect(opened.getByRole('heading', { name: 'Desktop handover' })).toBeVisible()
  // The tabs stand in the window's top bar, beside its ×.
  const tabs = page.locator('[data-overlay]').getByRole('radiogroup', { name: 'Task view' })
  await expect(tabs.getByRole('radio', { name: 'Review' })).toBeChecked()
  await tabs.getByRole('radio', { name: /^Task Thread/ }).click()
  await expect(opened).toHaveAttribute('data-tab', 'history')
  await page.locator('[data-overlay]').getByRole('button', { name: 'Close', exact: true }).click()
  await expect(opened).toHaveCount(0)

  // The space is kept while the Dashboard opens beside it.
  await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
  await expect.poll(() => app.context().pages().some(candidate => candidate !== page && candidate.url().startsWith(server.url))).toBe(true)
  await page.getByRole('button', { name: 'Handovers', exact: true }).click()
  await expect(card).toBeVisible()

  await card.getByRole('button', { name: 'Accept → Done', exact: true }).click()
  await expect(card).toHaveCount(0)
  await expect.poll(() => statusOf(server.api, task)).toBe('done')

  await page.getByRole('button', { name: 'Terminal', exact: true }).click()
  await typeLine(page, WINDOWS ? 'Write-Output $desk_marker' : 'printf "%s\\n" "$desk_marker"')
  await expectLine(page, 'terminal-still-open')
})


test('One move of a Control Center cell accepts every delivery in it, and Undo brings them back', async ({ server, win }) => {
  const { page } = win
  await ready(page)
  const first = await reportedTask(server.api, 'Accept the first delivery', 'todo', 'First delivery checked')
  const second = await reportedTask(server.api, 'Accept the second delivery', 'todo', 'Second delivery checked')

  await page.getByRole('button', { name: 'Handovers', exact: true }).click()
  await expect(cardOf(page, first)).toBeVisible()
  await expect(cardOf(page, second)).toBeVisible()

  // Two plain deliveries of the operator's own tasks share one To accept cell.
  const cell = page.locator('[data-cell^="to_accept:"]').filter({ has: cardOf(page, first) })
  await expect(cell).toHaveCount(1)
  await expect(cell.locator(`[data-card="${second}"]`)).toBeVisible()

  await cell.hover()
  await cell.getByRole('button', { name: /^Confirm all/ }).click()
  await expect(cardOf(page, first)).toHaveCount(0)
  await expect(cardOf(page, second)).toHaveCount(0)
  for (const task of [first, second]) await expect.poll(() => statusOf(server.api, task)).toBe('done')

  // One Undo (the header's, not the toast's) takes the whole move back: both tasks wait in the grid again.
  await page.locator('.cc3-head').getByRole('button', { name: /^Undo/ }).click()
  for (const task of [first, second]) await expect.poll(() => statusOf(server.api, task)).toBe('todo')
  await expect(cardOf(page, first)).toBeVisible()
  await expect(cardOf(page, second)).toBeVisible()
})
