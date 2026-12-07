import { test, expect, type Page } from '@playwright/test'

type Look = 'sparks' | 'numbers' | 'dot'

/**
 * The top bar when it does not fit (tk_b9d789c6). A busy bar (monitor on,
 * timers, a capture alert) is wider than most windows; its row stayed one
 * line, so its last controls ran off the screen, and the theme button's
 * sr-only label (absolute, no positioned ancestor) hung off the page past
 * the app's overflow-hidden frame and made the whole page scroll sideways.
 * At every width the bar's controls are on screen and the page does not
 * scroll sideways; a bar that fits is still one row of the usual height.
 */

/**
 * The bar as it looks on a working day: the monitor on (sparks, network,
 * ping, an open warning), a timer running, a capture alert. The demo server
 * has the monitor off and no timer, which leaves the bar short.
 */
async function busyBar(page: Page, look: Look = 'sparks') {
  const now = Date.now() / 1000
  const sample = { ts: now, cpu: 37, mem_pct: 71, net_rx: 1.4 * 1024 ** 2, net_tx: 220 * 1024, ping_ms: 42 }
  await page.route('**/api/monitor/now', (r) => r.fulfill({ json: {
    enabled: true, running: true, interval: 5, topbar: look,
    host: { name: 'laptop', os: 'linux', cpus: 8, threads: 16, memory: 16 * 1024 ** 3, boot: now - 86400 },
    ts: now, sample, spark: Array.from({ length: 40 }, (_, i) => ({ ...sample, ts: now - 5 * (40 - i), cpu: 20 + (i % 7) * 5 })),
    ping: { ok: true, ms: 42, at: now, host: '1.1.1.1' }, cost: null,
    open: [{ id: 1, key: 'mem', kind: 'memory', severity: 'warning', title: 'Memory is above its alert', started: now - 600, ended: null }],
    today: { warning: 1 }, unseen: 1,
  } }))
  await page.route('**/api/time/running', (r) => r.fulfill({ json: { running: [
    { id: 'te_1', project: 'a-project-with-a-long-name', started_at: new Date(Date.now() - 3_600_000).toISOString(), status: 'running', source: 'auto' },
    { id: 'te_2', project: 'beta-corp', started_at: new Date(Date.now() - 600_000).toISOString(), status: 'running' },
  ] } }))
  await page.route('**/api/capture/health', (r) => r.fulfill({ json: {
    ok: false, missed: [], errors: [{ at: '', project: 'alpha-labs', agent_id: 'x', tool: 'claude-code', error: 'hook failed' }],
    errors_n: 3, watched: 2, lost: [{ project: 'alpha-labs', tool: 'claude-code', sessions: 12, last_at: now, ignored: false }],
  } }))
}

async function topbar(page: Page) {
  return page.evaluate(() => {
    const bar = document.querySelector('header[role="banner"]')!
    const box = bar.getBoundingClientRect()
    const controls = Array.from(bar.querySelectorAll('button, input, a'))
      .map((el) => ({ el, r: el.getBoundingClientRect() }))
      .filter(({ r }) => r.width > 0 && r.height > 0)
    const name = (el: Element) => el.getAttribute('aria-label') ?? el.getAttribute('title') ?? el.textContent ?? ''
    const s = document.scrollingElement!
    return {
      pageScroll: s.scrollWidth - s.clientWidth,
      barHeight: box.height,
      // Controls whose box leaves the window: the app's frame clips them.
      clipped: controls.filter(({ r }) => r.left < -1 || r.right > window.innerWidth + 1).map(({ el }) => name(el)),
      // Controls that leave the bar's usual height (a second row would).
      offRow: controls.filter(({ r }) => r.top < box.top - 1 || r.bottom > box.top + 48 + 1).map(({ el }) => name(el)),
      order: controls.map(({ el }) => name(el)),
      crumb: (bar.querySelector('a[href="/"]')?.getBoundingClientRect().width) ?? 0,
    }
  })
}

const usualHeight = (page: Page) => page.evaluate(() =>
  parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--topbar-height')))

// The theme button's label names the stored mode, and that mode is a synced
// pref: the server's ui_prefs.json is shared by the whole run, so a spec that
// opened the dark theme earlier (every-page.spec.ts) leaves "Theme: Dark" for
// every later page. The button is matched by what it is, not by the mode.
const FITTING_ORDER: (string | RegExp)[] = [
  'Overview',
  'No timer is running — open the Timer page',
  'All normal — open the monitor',
  'Terminal (off) — ` shows and hides the terminal',
  'Search',
  'Quick note — empty',
  /^Theme: (System \((light|dark)\)|Light|Dark)\. Click to switch\.$/,
]

test.describe('narrow-topbar:', () => {
  for (const look of ['sparks', 'numbers', 'dot'] as const) {
    test(`a busy bar (${look}) stays on screen and the page never scrolls sideways`, async ({ page }) => {
      await busyBar(page, look)
      await page.setViewportSize({ width: 1440, height: 900 })
      await page.goto('/')
      await expect(page.getByText('12 chats not recorded')).toBeVisible()
      await expect(page.getByRole('link', { name: /2 timers running/ })).toBeVisible()
      await expect(page.getByRole('search')).toBeVisible()
      await page.waitForLoadState('networkidle')
      const failures: string[] = []
      for (const width of [360, 400, 600, 760, 900, 1000, 1100, 1280, 1440]) {
        await page.setViewportSize({ width, height: 900 })
        await page.waitForTimeout(400) // the sidebar's width transition
        const m = await topbar(page)
        if (m.pageScroll > 0) failures.push(`${width}px: the page scrolls sideways by ${m.pageScroll}px`)
        if (m.clipped.length) failures.push(`${width}px: off screen: ${m.clipped.join(' | ')}`)
        if (m.crumb < 20) failures.push(`${width}px: the "Overview" crumb is squeezed to ${Math.round(m.crumb)}px`)
      }
      expect(failures).toEqual([])
    })
  }

  test('on a wrapped bar the quick note opens below the bar, not over it', async ({ page }) => {
    await busyBar(page)
    await page.setViewportSize({ width: 1000, height: 900 })
    await page.goto('/')
    await expect(page.getByText('12 chats not recorded')).toBeVisible()
    const header = page.getByRole('banner')
    const bar = (await header.boundingBox())!
    expect(bar.height, 'the bar wraps at this width').toBeGreaterThan(await usualHeight(page))
    await header.getByRole('button', { name: /Quick note/ }).click()
    const panel = page.getByRole('dialog', { name: 'Quick note' })
    await expect(panel).toBeVisible()
    const box = (await panel.boundingBox())!
    expect(box.y).toBeGreaterThanOrEqual(bar.y + bar.height)
    await page.keyboard.press('Escape')
    await expect(panel).toHaveCount(0)
  })

  test('on a bar that fits the quick note opens where it always did', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto('/')
    await page.getByRole('banner').getByRole('button', { name: /Quick note/ }).click()
    const panel = page.getByRole('dialog', { name: 'Quick note' })
    await expect(panel).toBeVisible()
    const box = (await panel.boundingBox())!
    expect(box.y).toBe(56)
    expect(1280 - (box.x + box.width)).toBe(16)
  })

  test('at 400px the «With agents» card takes the page width', async ({ page }) => {
    await busyBar(page)
    await page.setViewportSize({ width: 400, height: 844 })
    await page.goto('/')
    await expect(page.getByText('12 chats not recorded')).toBeVisible()
    const year = page.locator('section[aria-label="The year"]')
    await expect(year).toBeVisible()
    const content = await page.locator('#main > div').evaluate((el) => el.clientWidth - 2 * parseFloat(getComputedStyle(el).paddingLeft))
    expect((await year.boundingBox())!.width).toBeGreaterThanOrEqual(content - 1)
  })

  // A bar that fits (the demo data) is one row of the usual height, its
  // controls in the same order.
  for (const width of [1280, 1440]) {
    test(`at ${width}px a bar that fits is one row of the usual height`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/')
      await expect(page.getByRole('search')).toBeVisible()
      await page.waitForLoadState('networkidle')
      const m = await topbar(page)
      expect(m.pageScroll).toBeLessThanOrEqual(0)
      expect(m.clipped).toEqual([])
      expect(m.offRow).toEqual([])
      expect(m.barHeight).toBe(await usualHeight(page))
      expect(m.order).toHaveLength(FITTING_ORDER.length)
      FITTING_ORDER.forEach((want, i) => {
        if (typeof want === 'string') expect(m.order[i], `control ${i}`).toBe(want)
        else expect(m.order[i], `control ${i}`).toMatch(want)
      })
    })
  }
})
