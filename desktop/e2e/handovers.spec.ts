import { expect, expectLine, PROJECT, ready, test, typeLine, WINDOWS } from './fixtures'

const REPORTER = 'agent-genesis-2608-01'
const AGENT_HEADERS = { 'X-SP-Via': 'mcp' }

test('Handovers is a third Aqua space that can accept a report and return to the same terminal', async ({ server, win }) => {
  const { app, page } = win
  await ready(page)
  const created = await server.api.post('/api/tasks', { data: {
    project: PROJECT, title: 'Desktop handover', status: 'doing', agent_id: 'operator',
    created_date: '2611-29', created_time: '12:34',
  } })
  expect(created.ok(), await created.text()).toBeTruthy()
  const task = (await created.json()).metadata.id
  const reported = await server.api.post('/api/tasks/' + task + '/report', { headers: AGENT_HEADERS, data: {
    agent_id: REPORTER, summary: 'Reader checked',
    handover: { done: 'This is the report body.', not_promised: 'Board changes.', questions: 'Can you read it?' },
  } })
  expect(reported.ok(), await reported.text()).toBeTruthy()

  await typeLine(page, WINDOWS ? "$desk_marker = 'terminal-still-open'" : 'desk_marker=terminal-still-open')
  await page.getByRole('button', { name: 'Handovers', exact: true }).click()
  await page.getByRole('button', { name: /^Desktop handover/ }).click()
  await expect(page.getByRole('heading', { name: 'Desktop handover' })).toBeVisible()
  await expect(page.getByText('This is the report body.')).toBeVisible()
  await expect(page.getByText('Board changes.')).toBeVisible()
  await expect(page.getByText('Can you read it?')).toBeVisible()

  await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
  await expect.poll(() => app.context().pages().some(candidate => candidate !== page && candidate.url().startsWith(server.url))).toBe(true)
  await page.getByRole('button', { name: 'Handovers', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Desktop handover' })).toBeVisible()
  await page.keyboard.press('a')
  await expect(page.getByRole('heading', { name: 'Desktop handover' })).toHaveCount(0)
  const done = await server.api.get('/api/tasks/' + task)
  expect(done.ok(), await done.text()).toBeTruthy()
  expect((await done.json()).metadata.status).toBe('done')

  await page.getByRole('button', { name: 'Terminal', exact: true }).click()
  await typeLine(page, WINDOWS ? 'Write-Output $desk_marker' : 'printf "%s\\n" "$desk_marker"')
  await expectLine(page, 'terminal-still-open')
})


test('Ready to close keeps a refused row visible and accepts the other checked task', async ({ server, win }) => {
  const { page } = win
  await ready(page)
  const tasks: string[] = []
  for (const title of ['Keep the old selection', 'Accept the open card']) {
    const response = await server.api.post('/api/tasks', { data: {
      project: PROJECT, title, status: 'todo', agent_id: 'operator',
      created_date: '2611-29', created_time: '12:35',
    } })
    expect(response.ok(), await response.text()).toBeTruthy()
    tasks.push((await response.json()).metadata.id)
  }
  const [stale, readyTask] = tasks
  const review = await server.api.post('/api/notes/write', { headers: AGENT_HEADERS, data: {
    agent_id: REPORTER, project: PROJECT, kind: 'review',
    text: '# Desktop board review\n\n## Ready to close?\n\n- [ ] ' + stale + ' · check again\n- [ ] ' + readyTask + ' · ready',
  } })
  expect(review.ok(), await review.text()).toBeTruthy()

  await page.getByRole('button', { name: 'Handovers', exact: true }).click()
  await page.getByRole('button', { name: 'Ready to close?', exact: true }).click()
  await page.getByRole('checkbox', { name: /check again/ }).check()
  await page.getByRole('checkbox', { name: /· ready$/ }).check()

  const replaced = await server.api.post('/api/tasks/' + stale + '/report', { headers: AGENT_HEADERS, data: {
    agent_id: REPORTER, summary: 'New report since selection',
  } })
  expect(replaced.ok(), await replaced.text()).toBeTruthy()
  await page.getByRole('button', { name: 'Apply selected (2)' }).click()
  await expect(page.getByRole('alert').filter({ hasText: stale })).toContainText('changed')
  await expect(page.getByText('Accepted 1')).toBeVisible()
  await expect(page.getByRole('checkbox', { name: /check again/ })).toBeChecked()

  for (const [id, status] of [[stale, 'todo'], [readyTask, 'done']]) {
    const response = await server.api.get('/api/tasks/' + id)
    expect(response.ok(), await response.text()).toBeTruthy()
    expect((await response.json()).metadata.status).toBe(status)
  }
})
