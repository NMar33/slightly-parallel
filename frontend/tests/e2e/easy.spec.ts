import { expect, test } from '@playwright/test'

test('the operator can mark and filter an easy task from the board', async ({ page, request }, info) => {
  const project = 'pdr-framework-dev'
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  for (const title of ['An easy board task', 'A regular board task']) {
    const made = await request.post('/api/tasks', { data: { project, title, status: 'todo', actor: 'operator' } })
    expect(made.ok(), await made.text()).toBeTruthy()
  }

  // For the failure below: every stretch of 50 ms or more in which the page's main thread did nothing else.
  await page.addInitScript(() => {
    const tasks: Array<{ start: number; ms: number }> = []
    Reflect.set(window, '__spLongTasks', tasks)
    try {
      new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) tasks.push({ start: Math.round(entry.startTime), ms: Math.round(entry.duration) })
      }).observe({ type: 'longtask', buffered: true })
    } catch { /* a browser without long-task timing: the list stays empty */ }
  })
  await page.goto(`/project/${project}#tasks`)
  const easy = page.getByRole('button', { name: 'Edit task: An easy board task', exact: true })
  const regular = page.getByRole('button', { name: 'Edit task: A regular board task', exact: true })
  await expect(regular).toBeVisible()
  const clicked = await page.evaluate(() => Math.round(performance.now()))
  await easy.click()
  const window = page.getByRole('dialog', { name: 'Edit task' })
  const toggle = window.getByRole('button', { name: '#easy', exact: true })
  try {
    await expect(toggle).toHaveAttribute('aria-pressed', 'false')
  } catch (error) {
    // On macOS (run 47582146063) the task window's code arrived 120 ms after
    // the click and the page then made no request at all for 5.3 s; the
    // dialog opened after this wait had ended. The trace cannot say what held
    // the page. The wait stays as it is; the next failure says whether the
    // page was hidden or unfocused and how long its main thread was busy.
    const state = await page.evaluate(() => ({
      visibility: document.visibilityState,
      focused: document.hasFocus(),
      now: Math.round(performance.now()),
      longTasks: Reflect.get(window, '__spLongTasks') as Array<{ start: number; ms: number }>,
    })).catch((failure: unknown) => ({ unreadable: String(failure) }))
    await info.attach('page state when the task window did not open', {
      body: JSON.stringify({ clicked, ...state }, null, 2), contentType: 'application/json',
    })
    throw error
  }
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
