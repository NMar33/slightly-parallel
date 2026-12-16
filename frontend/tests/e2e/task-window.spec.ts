import { randomUUID } from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { expect, test, type Locator, type Page } from '@playwright/test'

/**
 * The task window in a real browser: the three tabs stand in its top bar
 * and do not move with the task's text, the title and the text are read on
 * Review and Task Thread only, the milestone field takes one row whatever
 * the number of milestones, and focus mode opens a long field over the
 * whole window — Escape puts it back and leaves the window open.
 *
 * SP_E2E_SHOT_DIR names a folder for pictures of each state (a light and a dark
 * colour scheme, two widths); without it the test only checks.
 */

const PROJECT = 'beta-corp'
const LONG = Array.from({ length: 60 }, (_, i) => `Step ${i + 1} of the demo recipe: weigh, mix, rest and bake until done.`).join(' ')
const MILESTONES = Array.from({ length: 10 }, (_, i) => ({
  id: `ms_demo${i}`, project: PROJECT, title: `Demo milestone ${i + 1}: the catalogue reads on a phone`, status: i < 3 ? 'reached' : 'planned', tasks: [],
}))

async function shot(page: Page, name: string): Promise<void> {
  const dir = process.env.SP_E2E_SHOT_DIR
  if (!dir) return
  fs.mkdirSync(dir, { recursive: true })
  await page.screenshot({ path: path.join(dir, `${name}.png`) })
}

/** The colour scheme that stands for each theme. */
const SCHEME = { light: 'sp-paper', dark: 'sp-now' } as const

const box = async (el: Locator) => (await el.boundingBox())!

for (const theme of ['light', 'dark'] as const) {
  for (const width of [1000, 1400]) {
    test(`the task window at ${width}px, ${theme}: tabs in the top bar, one-row milestone, focus mode`, async ({ page, request }) => {
      // The whole walk in one page, on a machine that runs other suites beside it.
      test.setTimeout(120_000)
      // The theme is a pref the run's one server keeps for every spec: this page reads its own and writes none.
      await page.addInitScript((mode) => { try { localStorage.setItem('sp-theme', mode) } catch { /* fine */ } }, theme)
      await page.route((url) => url.pathname === '/api/prefs', async (route) => {
        if (route.request().method() !== 'GET') return route.fulfill({ json: { ok: true } })
        const answer = await route.fetch()
        const body = await answer.json() as { prefs?: Record<string, string> }
        return route.fulfill({ response: answer, json: { ...body, prefs: { ...body.prefs, 'sp-theme': theme } } })
      })
      // The pages take their colours from the colour scheme (Settings › Terminal), a setting of the same shared server.
      await page.route((url) => url.pathname === '/api/settings', async (route) => {
        if (route.request().method() !== 'GET') return route.fulfill({ json: { ok: true } })
        const answer = await route.fetch()
        const body = await answer.json() as { groups: Array<{ settings: Array<{ key: string; value: unknown }> }> }
        const wanted: Record<string, string> = { 'terminal.scheme': SCHEME[theme], 'terminal.scheme_scope': 'window' }
        for (const [key, value] of Object.entries(wanted)) {
          const held = body.groups.flatMap((g) => g.settings).find((x) => x.key === key)
          if (held) held.value = value
          else body.groups[0]?.settings.push({ key, value })
        }
        return route.fulfill({ response: answer, json: body })
      })
      await page.setViewportSize({ width, height: 800 })
      const title = `A demo task with a long text ${randomUUID()}`
      await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
      const created = await request.post('/api/tasks', { data: { project: PROJECT, title, description: LONG, status: 'todo', actor: 'operator' } })
      expect(created.ok(), await created.text()).toBeTruthy()
      await page.route((url) => url.pathname === '/api/milestones', (route) => route.fulfill({ json: { milestones: MILESTONES } }))

      await page.goto(`/project/${PROJECT}#tasks`)
      await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
      const dialog = page.getByRole('dialog')
      // The scheme really applied: a light ground or a dark one.
      const ground = await page.evaluate(() => getComputedStyle(document.body).backgroundColor)
      const [red = 0, green = 0, blue = 0] = (ground.match(/\d+/g) ?? []).map(Number)
      expect((red + green + blue) / 3 > 128, `the ${theme} ground is ${ground}`).toBe(theme === 'light')
      const tabs = dialog.getByRole('radiogroup', { name: 'Task view' })
      const close = dialog.getByRole('button', { name: 'Close', exact: true })
      await expect(tabs.getByRole('radio')).toHaveText([/^Review$/, /^Task Thread/, /^Task card$/])

      // Opened from the board: the task's card. The tabs are in the bar of the ×.
      await expect(tabs.getByRole('radio', { name: 'Task card' })).toHaveAttribute('aria-checked', 'true')
      const onCard = await box(tabs)
      expect(Math.abs(onCard.y + onCard.height / 2 - ((await box(close)).y + (await box(close)).height / 2))).toBeLessThan(8)
      const window_ = dialog.locator('[data-window]')
      await expect(window_.locator('h2.text-20')).toHaveCount(0)
      await expect(window_.locator('[data-task-text]')).toHaveCount(0)
      await expect(window_.locator('[data-status="todo"]')).toHaveText('To do')
      await expect(dialog.getByLabel('Title')).toHaveValue(title)
      // On its card the window is named by the editor's heading.
      await expect(page.getByRole('dialog', { name: 'Edit task' })).toBeVisible()

      // The milestone field: one row, ten milestones behind a click.
      const milestone = dialog.getByRole('button', { name: 'Milestone: none' })
      await expect(milestone).toBeVisible()
      expect((await box(milestone)).height).toBeLessThan(40)
      await milestone.click()
      const list = dialog.getByRole('listbox', { name: 'Milestone' })
      await expect(list.getByRole('option')).toHaveCount(8)
      await expect(list.getByRole('button', { name: /Reached · 3/ })).toBeVisible()
      // The list stays inside the window: nothing to scroll sideways.
      expect(await dialog.evaluate((el) => [el.scrollLeft, el.scrollWidth <= el.clientWidth + 1])).toEqual([0, true])
      await shot(page, `${theme}-${width}-3-milestone-list`)
      await dialog.getByRole('searchbox', { name: 'Find a milestone' }).fill('milestone 2')
      await expect(list.getByRole('option')).toHaveCount(1)
      await page.keyboard.press('Escape')
      await expect(list).toHaveCount(0)
      await expect(dialog).toBeVisible()
      await shot(page, `${theme}-${width}-1-card`)

      // Focus mode on the description: over the whole window, Escape puts it back, the window stays.
      const text = dialog.locator('#task-desc')
      await expect(text).toHaveValue(LONG)
      await dialog.getByLabel('Title').fill(`${title} — edited`)
      await text.focus()
      await text.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(11, 11))
      const small = await box(text)
      await dialog.getByRole('button', { name: 'Focus mode', exact: true }).click()
      const whole = await box(dialog)
      const large = await box(text)
      expect(large.width).toBeGreaterThan(whole.width * 0.85)
      expect(large.height).toBeGreaterThan(whole.height * 0.7)
      expect(large.height).toBeGreaterThan(small.height)
      await expect(text).toBeFocused()
      expect(await text.evaluate((el: HTMLTextAreaElement) => el.selectionStart)).toBe(11)
      await page.keyboard.type('TYPED ')
      await shot(page, `${theme}-${width}-4-focus-mode`)
      await page.keyboard.press('Escape')
      await expect(dialog).toBeVisible()
      await expect(dialog.locator('[data-focus-mode="on"]')).toHaveCount(0)
      await expect(text).toHaveValue(LONG.slice(0, 11) + 'TYPED ' + LONG.slice(11))
      expect((await box(text)).height).toBeLessThan(large.height)

      // The keyboard walks the tabs; they stay where they were, and the edit is kept.
      await tabs.getByRole('radio', { name: 'Task card' }).focus()
      await page.keyboard.press('ArrowLeft')
      await expect(tabs.getByRole('radio', { name: /^Task Thread/ })).toHaveAttribute('aria-checked', 'true')
      await expect(window_.locator('h2.text-20')).toHaveText(title)
      await expect(window_.locator('[data-task-text]')).toBeVisible()
      expect(await box(tabs)).toEqual(onCard)
      await shot(page, `${theme}-${width}-2-thread`)
      await page.keyboard.press('ArrowLeft')
      await expect(tabs.getByRole('radio', { name: 'Review' })).toHaveAttribute('aria-checked', 'true')
      await expect(window_.locator('h2.text-20')).toHaveText(title)
      expect(await box(tabs)).toEqual(onCard)
      await shot(page, `${theme}-${width}-5-review`)
      await tabs.getByRole('radio', { name: 'Task card' }).click()
      await expect(tabs.getByRole('radio', { name: 'Task card' })).toHaveAttribute('aria-checked', 'true')
      expect(await box(tabs)).toEqual(onCard)
      await expect(dialog.getByLabel('Title')).toHaveValue(`${title} — edited`)
      await expect(text).toHaveValue(LONG.slice(0, 11) + 'TYPED ' + LONG.slice(11))
      // Nothing wider than the window.
      expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
    })
  }
}

test('in a narrow window the three tabs stay inside the top bar', async ({ page, request }) => {
  await page.setViewportSize({ width: 1000, height: 800 })
  const title = `A demo task for a narrow window ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', { data: { project: PROJECT, title, status: 'todo', actor: 'operator' } })
  expect(created.ok(), await created.text()).toBeTruthy()
  await page.goto(`/project/${PROJECT}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const dialog = page.getByRole('dialog')
  const tabs = dialog.getByRole('radiogroup', { name: 'Task view' })
  await expect(tabs.getByRole('radio')).toHaveCount(3)
  for (const width of [400, 560]) {
    await page.setViewportSize({ width, height: 800 })
    const frame = await box(dialog)
    for (const tab of await tabs.getByRole('radio').all()) {
      const at = await box(tab)
      expect(at.x, `${width}px: a tab starts inside the window`).toBeGreaterThanOrEqual(frame.x)
      expect(at.x + at.width, `${width}px: a tab ends inside the window`).toBeLessThanOrEqual(frame.x + frame.width)
      expect(at.width, `${width}px: a tab can be hit`).toBeGreaterThan(40)
    }
    const close = await box(dialog.getByRole('button', { name: 'Close', exact: true }))
    expect(close.x + close.width).toBeLessThanOrEqual(frame.x + frame.width)
  }
})

test('two short milestones are a row of buttons that fits the card at 1000 px', async ({ page, request }) => {
  await page.setViewportSize({ width: 1000, height: 800 })
  const title = `A demo task with two milestones ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', { data: { project: PROJECT, title, status: 'todo', actor: 'operator' } })
  expect(created.ok(), await created.text()).toBeTruthy()
  const two = ['Bake the bread', 'Set the table'].map((name, i) => ({ id: `ms_two${i}`, project: PROJECT, title: name, status: 'planned', tasks: [] }))
  await page.route((url) => url.pathname === '/api/milestones', (route) => route.fulfill({ json: { milestones: two } }))
  await page.goto(`/project/${PROJECT}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const dialog = page.getByRole('dialog')
  const row = dialog.getByRole('radiogroup', { name: 'Milestone' })
  await expect(row.getByRole('radio')).toHaveText(['Bake the bread', 'Set the table'])
  await expect(dialog.getByRole('button', { name: /^Milestone: / })).toHaveCount(0)
  // The row needs no sideways scroll of its own, and the window none either.
  expect(await row.evaluate((el) => el.parentElement!.scrollWidth <= el.parentElement!.clientWidth + 1)).toBe(true)
  expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
  await row.getByRole('radio', { name: 'Set the table' }).click()
  await expect(row.getByRole('radio', { name: 'Set the table' })).toHaveAttribute('aria-checked', 'true')
  await shot(page, 'dark-1000-6-milestone-row')
})

test('in a 360 px window a row of milestones that does not fit is the field with its list', async ({ page, request }) => {
  await page.setViewportSize({ width: 1000, height: 800 })
  const title = `A demo task with three milestones ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', { data: { project: PROJECT, title, status: 'todo', actor: 'operator' } })
  expect(created.ok(), await created.text()).toBeTruthy()
  // 14 + 13 + 13 characters: a row by the rule, 309 px of buttons.
  const three = ['Weigh the fl A', 'Weigh the f B', 'Weigh the f C'].map((name, i) => ({ id: `ms_three${i}`, project: PROJECT, title: name, status: 'planned', tasks: [] }))
  await page.route((url) => url.pathname === '/api/milestones', (route) => route.fulfill({ json: { milestones: three } }))
  await page.goto(`/project/${PROJECT}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const dialog = page.getByRole('dialog')
  const row = dialog.getByRole('radiogroup', { name: 'Milestone' })
  const field = dialog.getByRole('button', { name: /^Milestone: / })
  // Wide enough: the row, every button whole.
  await expect(row.getByRole('radio')).toHaveCount(3)
  await expect(field).toHaveCount(0)
  await page.setViewportSize({ width: 360, height: 800 })
  await expect(field).toBeVisible()
  await expect(row).toHaveCount(0)
  const frame = await box(dialog)
  const at = await box(field)
  expect(at.x).toBeGreaterThanOrEqual(frame.x)
  expect(at.x + at.width).toBeLessThanOrEqual(frame.x + frame.width)
  await field.click()
  await dialog.getByRole('listbox', { name: 'Milestone' }).getByRole('button', { name: 'Weigh the f C' }).click()
  await expect(dialog.getByRole('button', { name: 'Milestone: Weigh the f C' })).toBeVisible()
  // Back to a wide window: the row again, with the pick.
  await page.setViewportSize({ width: 1000, height: 800 })
  await expect(row.getByRole('radio', { name: 'Weigh the f C' })).toHaveAttribute('aria-checked', 'true')
})

test('the window of a new task hangs from the top of the page, where the window of an existing one does', async ({ page, request }) => {
  await page.setViewportSize({ width: 1400, height: 800 })
  const title = `A demo task to compare windows ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', { data: { project: PROJECT, title, status: 'todo', actor: 'operator' } })
  expect(created.ok(), await created.text()).toBeTruthy()
  await page.goto(`/project/${PROJECT}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const existing = await box(page.getByRole('dialog'))
  await page.getByRole('dialog').getByRole('button', { name: 'Close', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.getByRole('button', { name: 'Add task to To do', exact: true }).click()
  const fresh = page.getByRole('dialog', { name: 'New task' })
  await expect(fresh).toBeVisible()
  expect((await box(fresh)).y).toBe(existing.y)
  // Its description has focus mode too, over this window; Escape leaves the mode, not the window.
  await fresh.getByRole('button', { name: 'Focus mode', exact: true }).click()
  await expect(fresh.locator('[data-focus-mode="on"]')).toHaveCount(1)
  await page.keyboard.press('Escape')
  await expect(fresh.locator('[data-focus-mode="on"]')).toHaveCount(0)
  await expect(fresh).toBeVisible()
})

test('a window hung from the top ends on the page at every height, its last row whole', async ({ page, request }) => {
  // Four windows open and close at five heights.
  test.setTimeout(120_000)
  await page.setViewportSize({ width: 1000, height: 800 })
  const title = `A demo task for a short window ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', { data: { project: PROJECT, title, status: 'todo', actor: 'operator' } })
  expect(created.ok(), await created.text()).toBeTruthy()
  await page.goto(`/project/${PROJECT}#tasks`)
  // The frame's rule (Modal's `top`), on its two task windows: 240 px is the least height of the terminal
  // window, 500 a small pane, 720 and 800 are where the rule stops biting, 1000 is past it.
  for (const height of [240, 500, 720, 800, 1000]) {
    for (const which of ['existing', 'new'] as const) {
      await page.setViewportSize({ width: 1000, height: 800 })
      if (which === 'existing') await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
      else await page.getByRole('button', { name: 'Add task to To do', exact: true }).click()
      const dialog = page.getByRole('dialog')
      await expect(dialog.getByLabel('Title')).toBeVisible()
      await page.setViewportSize({ width: 700, height })
      const frame = await box(dialog)
      expect(frame.y, `${which} at ${height}px hangs from the top`).toBe(48)
      expect(frame.y + frame.height, `${which} at ${height}px ends on the page`).toBeLessThanOrEqual(height)
      // Scrolled to its end, the last button of the window is whole on the page.
      await dialog.evaluate((el) => { el.scrollTop = el.scrollHeight })
      const last = await box(dialog.getByRole('button').last())
      expect(last.y + last.height, `${which} at ${height}px: the last button is whole`).toBeLessThanOrEqual(height)
      await page.keyboard.press('Escape')
      await expect(page.getByRole('dialog')).toHaveCount(0)
    }
  }
})
