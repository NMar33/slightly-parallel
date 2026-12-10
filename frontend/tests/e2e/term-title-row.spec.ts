import { expect, test, type Page } from '@playwright/test'

/**
 * The terminal window's title row in a browser tab, which can be narrower
 * than the app's own window (420 px). At every width the two ends of the
 * row leave the window name alone and stay inside the row, clear of the
 * right sidebar's button; the squares' small lines go before any control,
 * and the time square stays.
 */

async function titleRow(page: Page) {
  await page.route('**/api/terminal/state', (route) => route.fulfill({
    json: { enabled: true, supported: true, projects: { 'paper-notes': '/tmp/paper-notes' }, token: 'test', tmux: false },
  }))
  await page.route('**/api/terminal/sessions', (route) => route.fulfill({ json: { sessions: [{
    id: 'one', label: 'docs preview', kind: 'shell', role: 'shell', project: 'paper-notes', cwd: '', command: '', agent_id: '', task_id: '',
    created: '2026-12-06T12:00:00', backend: 'plain', state: 'shell', last_output: 0, program: '',
  }], counts: {} } }))
  await page.route('**/api/terminal/services', (route) => route.fulfill({ json: { services: [
    { id: 'dev', label: 'dev-server', kind: 'server', state: 'up', reason: 'process_running' },
  ] } }))
  await page.route('**/api/monitor/now', (route) => route.fulfill({ json: { enabled: true, sample: { cpu: 30, mem_pct: 60, temp_c: 50 }, spark: [] } }))
  await page.route('**/api/time/running', (route) => route.fulfill({ json: { running: [] } }))
  await page.route('**/api/time/auto', (route) => route.fulfill({ json: { working: [], away: [], modes: {}, default_mode: 'remind' } }))
  await page.route('**/api/time/summary**', (route) => route.fulfill({ json: {
    today_min: 386, week_min: 2100, per_project_min: { 'paper-notes': { today: 50, week: 200 } },
  } }))
}

const spans = (page: Page) => page.evaluate(() => {
  const shown = (root: Element | null) => [...(root?.querySelectorAll('button') ?? [])]
    .filter((b) => (b as HTMLElement).offsetParent !== null).map((b) => b.getBoundingClientRect())
  const grid = document.querySelector('[data-window-title-grid]')!
  const name = document.querySelector('[data-window-name]')!.getBoundingClientRect()
  const controls = document.querySelector('[data-window-title-controls]')!.getBoundingClientRect()
  const left = shown(grid.firstElementChild)
  const right = shown(document.querySelector('[data-window-actions]'))
  const square = document.querySelector('[data-time-square]')
  return {
    leftEnd: Math.max(...left.map((r) => r.right)), nameLeft: name.left, nameRight: name.right, nameWidth: name.width,
    rightStart: Math.min(...right.map((r) => r.left)), rightEnd: Math.max(...right.map((r) => r.right)), controlsRight: controls.right,
    toggleLeft: document.querySelector('[data-toggle="right"]')!.getBoundingClientRect().left,
    small: [...document.querySelectorAll('[data-square-small]')].some((e) => getComputedStyle(e).display !== 'none'),
    square: !!square && getComputedStyle(square).display !== 'none',
  }
})

for (const width of [360, 380, 440, 640, 1000, 1500]) {
  test(`at ${width} px the title row's ends leave the window name alone and stay in the row`, async ({ page }) => {
    await titleRow(page)
    await page.setViewportSize({ width, height: 600 })
    await page.goto('/term')
    await expect(page.locator('[data-time-square]')).toHaveCount(1)
    const at = await spans(page)
    expect(at.leftEnd, 'the left group ends before the name').toBeLessThanOrEqual(at.nameLeft)
    expect(at.rightStart, 'the right group starts after the name').toBeGreaterThanOrEqual(at.nameRight)
    expect(at.rightEnd, 'the right group stays inside the row').toBeLessThanOrEqual(at.controlsRight + 1)
    expect(at.rightEnd, 'the right group stays clear of the sidebar button').toBeLessThanOrEqual(at.toggleLeft)
    expect(at.nameWidth, 'the name keeps a few letters').toBeGreaterThanOrEqual(30)
    if (width < 640) expect(at.small, 'the squares\' small lines are gone').toBe(false)
    expect(at.square, 'the time square stays').toBe(true)
  })
}
