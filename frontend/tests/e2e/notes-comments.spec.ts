import { expect, test } from '@playwright/test'

test('Notes keeps separate comments on a checklist item and on the whole note', async ({ page, request }) => {
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  // A chat the demo data recorded in pdr-framework-dev: an agent Slightly Parallel
  // has no chat of writes nothing.
  const agent = { project: 'pdr-framework-dev', agent_id: 'mira-sztern-lenses-2608-09', kind: 'report' }
  const write = (body: Record<string, unknown>) => request.post('/api/notes/write', {
    headers: { 'X-SP-Via': 'mcp' },
    data: { ...agent, ...body },
  })
  const created = await write({ text: '# Comment review\n\n## Checklist\n\n- [ ] Keep this item' })
  expect(created.ok(), await created.text()).toBeTruthy()
  const { id } = await created.json() as { id: string }

  await page.goto(`/notes?note=${id}`)
  // This attempt's note by its id: a retry writes another «Comment review» into the same data.
  const note = page.locator(`article[data-note="${id}"]`)
  const rowComment = note.getByRole('button', { name: 'Comment on: Keep this item', exact: true })
  const noteComment = note.getByRole('button', { name: 'Comment on the note', exact: true })
  const tick = note.getByRole('checkbox', { name: 'Keep this item' })
  const input = note.getByRole('textbox', { name: 'Comment', exact: true })
  const send = note.getByRole('button', { name: 'Send comment', exact: true })

  // One item, one comment button: in this attempt the page draws it once.
  await expect(rowComment).toHaveCount(1)
  await rowComment.click()
  await input.fill('Keep the desktop layout.\nCheck the mobile layout separately.')
  await send.click()
  await expect(note.getByRole('paragraph').filter({ hasText: 'Keep the desktop layout.' })).toBeVisible()
  await expect(tick).not.toBeChecked()
  await rowComment.click()

  await noteComment.click()
  await input.fill('These comments apply to this review.')
  await send.click()
  await expect(note.getByRole('paragraph').filter({ hasText: 'These comments apply to this review.' })).toBeVisible()

  await page.reload()
  await expect(tick).not.toBeChecked()
  const saved = await request.get(`/api/notes/${id}/agent`)
  expect(saved.ok()).toBeTruthy()
  const detail = await saved.json()
  expect(detail.comments).toMatchObject([
    { text: 'Keep the desktop layout.\nCheck the mobile layout separately.', section: 'Checklist', label: 'Keep this item', version: 1 },
    { text: 'These comments apply to this review.', item: null, version: 1 },
  ])
  await rowComment.click()
  await expect(note.getByRole('paragraph').filter({ hasText: 'Keep the desktop layout.' })).toBeVisible()

  // The chat reads the operator's comments before its next version, as the notes tool does
  // (a GET marks no chat's read; the read is the chat's own, through MCP): a version over
  // comments it has not read is refused.
  const read = await request.post(`/api/notes/${id}/read`, {
    headers: { 'X-SP-Via': 'mcp' }, data: { agent_id: agent.agent_id, seen: detail.seen },
  })
  expect(read.ok(), await read.text()).toBeTruthy()
  const rewritten = await write({ id, base: 1, text: '# Comment review\n\n## Checklist\n\n- [ ] Check a different item' })
  expect(rewritten.ok(), await rewritten.text()).toBeTruthy()
  await page.reload()
  await expect(note.getByRole('checkbox', { name: 'Check a different item' })).toBeVisible()
  // The new version's one item has the one item comment button; the old item's comment is not drawn under it.
  await expect(note.getByRole('button', { name: /^Comment on: / })).toHaveCount(1)
  await noteComment.click()
  await expect(note.getByRole('paragraph').filter({ hasText: 'Keep the desktop layout.' })).toBeVisible()
  await expect(page.getByText('Keep this item', { exact: false })).toBeVisible()
  await expect(note.getByRole('paragraph').filter({ hasText: 'These comments apply to this review.' })).toBeVisible()
})

test('Notes holds one summary until the last visible reader leaves', async ({ page, request, context }) => {
  test.setTimeout(60_000)
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/notes/write', {
    headers: { 'X-SP-Via': 'mcp' },
    data: {
      project: 'pdr-framework-dev', agent_id: 'mira-sztern-lenses-2608-09', kind: 'report',
      text: '# Delivery review\n\n- [ ] Verify delivery',
    },
  })
  expect(created.ok(), await created.text()).toBeTruthy()
  const { id } = await created.json() as { id: string }
  const pulse = (target: typeof page) => target.waitForResponse(r =>
    r.url().endsWith(`/api/notes/${id}/visible`) && r.status() === 204)
  const second = await context.newPage()
  for (const tab of [page, second]) {
    await Promise.all([pulse(tab), tab.goto(`/notes?note=${id}`)])
  }
  const tick = second.locator(`article[data-note="${id}"]`).getByRole('checkbox', { name: 'Verify delivery' })
  await tick.click()
  await expect(tick).toBeChecked()
  const states = async () => {
    const response = await request.get(`/api/notes/${id}/full`)
    const { delivery } = await response.json()
    return Object.values<Array<{ state: string }>>(delivery.items).flat().map(item => item.state)
  }
  await expect.poll(states).toEqual(['pending'])
  // Chromium headless keeps both windows visible. Hide the one with the reply.
  const hide = async (tab: typeof page) => {
    await Promise.all([pulse(tab), tab.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
      document.dispatchEvent(new Event('visibilitychange'))
    })])
  }
  await hide(second)
  // Four more heartbeats from the other window span a whole quiet interval.
  for (let i = 0; i < 4; i++) await pulse(page)
  expect(await states()).toEqual(['pending'])
  await hide(page)
  await expect.poll(states, { timeout: 16_000 }).toEqual([expect.stringMatching(/^(sent|received|read)$/)])
  await second.close()
})
