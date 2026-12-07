import fs from 'node:fs'
import path from 'node:path'
import type { Page } from '@playwright/test'
import { expect, expectLine, PROMPT, ready, ROOT, test, typeLine } from './fixtures'
import { runPlan, touchpad } from './scrollProbe'

async function diagnosticsAction(page: Page) {
  // Shift+right-click opens the terminal's menu even over a command or link.
  await page.locator('.aqua-screen .xterm-screen').click({ button: 'right', modifiers: ['Shift'] })
  return page.getByRole('menuitem', { name: /Capture terminal state/ })
}

test('the terminal menu saves diagnostics without changing the displayed rows', async ({ win, shell }) => {
  const { page } = win
  // The prompt first: a line typed before the view is attached is held for a second at most (held-input.spec.ts), and a slow runner can take longer.
  await ready(page)
  await typeLine(page, 'echo diagnostic-42')
  const rows = page.locator('.aqua-screen .xterm-rows > div')
  // The result can arrive before the shell draws its next prompt.
  await expect.poll(async () => {
    const displayed = await rows.allTextContents()
    const result = displayed.findIndex((row) => row.trim() === 'diagnostic-42')
    return result >= 0 && displayed.slice(result + 1).some((row) => row.trimEnd().endsWith(PROMPT))
  }, { message: 'a new shell prompt after diagnostic-42' }).toBe(true)
  const before = await rows.allTextContents()

  const capture = await diagnosticsAction(page)
  const [response] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith(`/${shell.id}/diagnostics`)),
    capture.click(),
  ])
  expect(response.status()).toBe(201)
  const file = (await response.json() as { path: string }).path
  // Windows can spell the same temp directory with an 8.3 short name.
  expect(fs.realpathSync.native(path.dirname(file))).toBe(fs.realpathSync.native(path.join(ROOT, 'data', 'diagnostics')))
  const body = JSON.parse(fs.readFileSync(file, 'utf8'))
  expect(body.browser.dom.live).toEqual(before)
  expect(body.browser.xterm.live.rowsByIndex.some(({ text }: { text: string }) => text.trim() === 'diagnostic-42')).toBe(true)
  expect(body.browser.scrollLayer.live.pos).toBe(0)
  await expect(page.getByText(file, { exact: false })).toBeVisible()
  expect(await rows.allTextContents()).toEqual(before)
})

test('the diagnostic shortcut leaves the tmux history reader where it was', async ({ win, shell }) => {
  test.skip(shell.backend !== 'tmux' || process.platform === 'darwin', 'tmux reader and shortcut')
  const { page } = win
  await ready(page)
  await typeLine(page, 'i=0; while [ "$i" -lt 100 ]; do echo diagnostic-history-$i; i=$((i + 1)); done')
  await expectLine(page, 'diagnostic-history-99')
  await runPlan(page, touchpad(85), 15)
  const reader = page.locator('.sp-reader')
  const rows = reader.locator('.xterm-rows > div')
  await expect(reader).toBeVisible()
  await reader.locator('textarea').focus()
  await expect.poll(async () => (await rows.allTextContents()).join(' ')).not.toContain('diagnostic-history-99')
  const before = await rows.allTextContents()
  const [response] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith(`/${shell.id}/diagnostics`)),
    page.keyboard.press('Control+Alt+Shift+d'),
  ])
  expect(response.status()).toBe(201)
  const file = (await response.json() as { path: string }).path
  const snapshot = JSON.parse(fs.readFileSync(file, 'utf8')).browser
  expect(snapshot.xterm.reader.viewportY).toBeLessThan(snapshot.xterm.reader.baseY)
  expect(snapshot.dom.reader).toEqual(before)
  await expect(reader).toBeVisible()
  expect(await rows.allTextContents()).toEqual(before)
})

test('the diagnostic notice identifies inherited Windows permissions', async ({ win, shell }) => {
  const { page } = win
  await ready(page)
  await typeLine(page, 'echo diagnostic-42')
  await expectLine(page, 'diagnostic-42')
  await page.route(`**/api/terminal/sessions/${shell.id}/diagnostics`, async (route) => {
    const response = await route.fetch()
    const saved = await response.json()
    await route.fulfill({ response, json: { ...saved, owner_only: false } })
  })
  const capture = await diagnosticsAction(page)
  await capture.click()
  await expect(page.getByText(/On Windows the file inherits the folder.s permissions/)).toBeVisible()
})
