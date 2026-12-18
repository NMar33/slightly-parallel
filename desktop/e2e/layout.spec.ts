import type { ElectronApplication, Page } from '@playwright/test'
import { test, expect, LW, RW, mainBounds, ptySize, ready, termWidth, uncovered } from './fixtures'

/**
 * The window's layout: the sidebars grow the window and leave the terminal
 * alone, the title row folds, the workspaces button goes round.
 */

const toggle = (side: 'left' | 'right') => `[data-toggle="${side}"]`
const innerW = (page: Page) => page.evaluate(() => window.innerWidth)

test.describe('sidebars', () => {
  test('closing the outward right sidebar preserves the live grid while native resize is pending', async ({ win }) => {
    const { app, page } = win
    await ready(page)
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0].setSize(640, 500) })
    await expect.poll(() => innerW(page)).toBe(640)
    await expect.poll(async () => (await termWidth(page)).frame).toBe(640)
    const start = await termWidth(page)
    const tty = await ptySize(page)
    const side = page.getByRole('complementary', { name: 'Right sidebar' })
    await page.keyboard.press('Alt+BracketRight')
    await expect(side).toBeVisible()
    await expect.poll(() => innerW(page)).toBe(640 + RW)
    await expect.poll(() => termWidth(page)).toEqual(start)

    // Delay Electron applying the shrink, as the compositor sometimes does.
    await app.evaluate(({ BrowserWindow }) => {
      const window = BrowserWindow.getAllWindows()[0]
      const resize = window.setBounds.bind(window)
      let pending: Parameters<typeof resize> | undefined
      window.setBounds = (...args) => { pending = args }
      Object.assign(window, { applyDeferredSidebarBounds: () => {
        window.setBounds = resize
        if (pending) resize(...pending)
      } })
    })
    try {
      await page.keyboard.press('Alt+BracketRight')
      await expect(side).toHaveCount(0)
      expect(await innerW(page)).toBe(640 + RW)
      await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))))
      expect(await termWidth(page), 'the grid during the unacknowledged native shrink').toEqual(start)
      await expect(page.getByRole('textbox', { name: 'Terminal input' })).toBeFocused()
    } finally {
      await app.evaluate(({ BrowserWindow }) => {
        const window = BrowserWindow.getAllWindows()[0] as Electron.BrowserWindow & { applyDeferredSidebarBounds(): void }
        window.applyDeferredSidebarBounds()
      })
    }
    await expect.poll(() => innerW(page)).toBe(640)
    await expect.poll(() => termWidth(page)).toEqual(start)
    expect(await ptySize(page)).toEqual(tty)
  })

  for (const how of ['buttons', 'keys'] as const) {
    test(`sidebars by ${how}: the window grows by the panel and back; the terminal keeps its width and columns`, async ({ win }) => {
      const { app, page } = win
      await ready(page)
      const w0 = (await mainBounds(app)).width
      const t0 = await termWidth(page)
      const pty0 = await ptySize(page)
      const press = async (side: 'left' | 'right') => {
        if (how === 'buttons') await page.locator(toggle(side)).click()
        else await page.keyboard.press(side === 'left' ? 'Alt+BracketLeft' : 'Alt+BracketRight')
      }
      const check = async (grownBy: number, open: { left: boolean; right: boolean }) => {
        await expect.poll(async () => (await mainBounds(app)).width, { message: 'the window width' }).toBe(w0 + grownBy)
        await expect.poll(() => innerW(page)).toBe(w0 + grownBy)
        await expect(page.getByRole('complementary', { name: 'Left sidebar' })).toHaveCount(open.left ? 1 : 0)
        await expect(page.getByRole('complementary', { name: 'Right sidebar' })).toHaveCount(open.right ? 1 : 0)
        await expect(page.locator(toggle('left'))).toHaveAttribute('aria-pressed', String(open.left))
        await expect(page.locator(toggle('right'))).toHaveAttribute('aria-pressed', String(open.right))
        await expect.poll(() => termWidth(page), { message: 'the terminal width' }).toEqual(t0)
        expect(await uncovered(page, toggle('left')), 'the left button is covered').toBe(true)
        expect(await uncovered(page, toggle('right')), 'the right button is covered').toBe(true)
      }
      await press('left')
      await check(LW, { left: true, right: false })
      await press('right')
      await check(LW + RW, { left: true, right: true })
      // The shell's own size did not change while the window grew.
      expect(await ptySize(page)).toEqual(pty0)
      await press('left')
      await check(RW, { left: false, right: true })
      await press('right')
      await check(0, { left: false, right: false })
      // The page gives a window that never answered half a second, then takes
      // the room for the sidebar itself. That wait must not outlive the keys:
      // fast presses on Windows left the terminal 236 px short (107 columns of
      // 141) once the first press's wait ran out. Past it, nothing moves.
      await page.waitForTimeout(700)
      expect(await termWidth(page), 'the terminal width after the wait').toEqual(t0)
      expect(await ptySize(page)).toEqual(pty0)
    })
  }
})

test.describe('title row', () => {
  for (const how of ['alt+T', 'chevron'] as const) {
    test(`folds by ${how}: a thin row, the sidebar buttons in the tab strip at 12 px and working; one click unfolds it`, async ({ win }) => {
      const { app, page } = win
      await ready(page)
      const frame = page.locator('[data-aqua-frame]')
      const unfold = page.getByRole('button', { name: /^Unfold the title row/ })
      const t0 = await termWidth(page)
      if (how === 'alt+T') await page.keyboard.press('Alt+KeyT')
      else await page.getByRole('button', { name: /^Fold the title row/ }).click()
      await expect(frame).toHaveAttribute('data-folded', 'true')
      await expect.poll(async () => (await unfold.boundingBox())?.height).toBe(12)

      for (const side of ['left', 'right'] as const) {
        const b = page.locator(`${toggle(side)}[data-in="strip"]`)
        await expect(b).toHaveCount(1)
        expect((await b.boundingBox())?.width).toBe(12)
        // Inside the tab strip, below the thin row.
        const box = (await b.boundingBox())!
        expect(box.y).toBeGreaterThanOrEqual(12)
        expect(box.y + box.height).toBeLessThanOrEqual(12 + 32)
        expect(await uncovered(page, toggle(side)), `the ${side} button is covered`).toBe(true)
      }
      const w0 = (await mainBounds(app)).width
      await page.locator(toggle('right')).click()
      await expect.poll(async () => (await mainBounds(app)).width).toBe(w0 + RW)
      await expect(page.getByRole('complementary', { name: 'Right sidebar' })).toHaveCount(1)
      expect(await uncovered(page, toggle('right')), 'the right button is covered with its panel open').toBe(true)
      await page.locator(toggle('left')).click()
      await expect.poll(async () => (await mainBounds(app)).width).toBe(w0 + RW + LW)
      expect(await uncovered(page, toggle('left')), 'the left button is covered with its panel open').toBe(true)
      await page.locator(toggle('left')).click()
      await page.locator(toggle('right')).click()
      await expect.poll(async () => (await mainBounds(app)).width).toBe(w0)
      await expect.poll(() => termWidth(page)).toEqual(t0)

      await unfold.click()
      await expect(frame).not.toHaveAttribute('data-folded', 'true')
      await expect(page.getByRole('button', { name: /^Fold the title row/ })).toBeVisible()
      await expect(page.locator('[data-toggle][data-in="strip"]')).toHaveCount(0)
      await expect(page.locator('[data-toggle]')).toHaveCount(2)
    })
  }
})

test.describe('title row widths', () => {
  /** Where the left group's visible controls end, the name lies, and the right group's visible controls start. */
  const spans = (page: Page) => page.evaluate(() => {
    const shown = (root: Element | null) => [...(root?.querySelectorAll('button') ?? [])].filter((b) => (b as HTMLElement).offsetParent !== null).map((b) => b.getBoundingClientRect())
    const grid = document.querySelector('[data-window-title-grid]')!
    const name = document.querySelector('[data-window-name]')!.getBoundingClientRect()
    const controls = document.querySelector('[data-window-title-controls]')!.getBoundingClientRect()
    const left = shown(grid.firstElementChild)
    const right = shown(document.querySelector('[data-window-actions]'))
    return {
      leftEnd: Math.max(...left.map((r) => r.right)), nameLeft: name.left, nameRight: name.right, nameWidth: name.width,
      rightStart: Math.min(...right.map((r) => r.left)), rightEnd: Math.max(...right.map((r) => r.right)), controlsRight: controls.right,
      nameFull: document.querySelector('[data-window-name]')!.scrollWidth,
      // The app's own window buttons, outside the controls: after them, before the right sidebar's button.
      buttons: [...document.querySelectorAll('[data-window-buttons] button')].map((b) => b.getBoundingClientRect()).map((r) => ({ left: r.left, right: r.right })),
      toggleLeft: document.querySelector('[data-toggle="right"]')?.getBoundingClientRect().left ?? Infinity,
      small: [...document.querySelectorAll('[data-square-small]')].some((e) => getComputedStyle(e).display !== 'none'),
      square: !!document.querySelector('[data-time-square]') && getComputedStyle(document.querySelector('[data-time-square]')!).display !== 'none',
    }
  })

  async function setWindowWidth(app: ElectronApplication, page: Page, width: number, height = 500) {
    const clampedByDisplay = await app.evaluate(({ BrowserWindow, screen }, [w, h]) => {
      const window = BrowserWindow.getAllWindows()[0]!
      window.setSize(w, h)
      const area = screen.getDisplayMatching(window.getBounds()).workArea
      // Headless Ozone reports a 1×1 display while letting BrowserWindow take any size;
      // a real display narrower than `w` (such as a 1024×768 macOS runner) clamps NSWindow.
      return area.width > 1 && area.width < w
    }, [width, height] as const)
    if (clampedByDisplay) {
      await page.setViewportSize({ width, height })
    } else {
      const reached = await expect.poll(() => innerW(page), { timeout: 1500 }).toBe(width).then(() => true, () => false)
      if (!reached) await page.setViewportSize({ width, height })
    }
    await expect.poll(() => innerW(page)).toBe(width)
  }

  async function checkTitleRowAt(app: ElectronApplication, page: Page, width: number) {
    await setWindowWidth(app, page, width)
    await ready(page)
    await expect.poll(() => innerW(page)).toBe(width)
    // The time square comes with its first summary read, which can be slow on a CI machine.
    await expect.poll(async () => (await spans(page)).square, { message: 'the time square stays' }).toBe(true)
    const at = await spans(page)
    expect(at.leftEnd, 'the left group ends before the name').toBeLessThanOrEqual(at.nameLeft)
    expect(at.rightStart, 'the right group starts after the name').toBeGreaterThanOrEqual(at.nameRight)
    expect(at.rightEnd, 'the right group stays inside the row').toBeLessThanOrEqual(at.controlsRight + 1)
    expect(at.nameWidth, 'the name keeps a few letters').toBeGreaterThanOrEqual(30)
    // From 640 px the name is readable: whole, or at least 120 px of it.
    if (width >= 640) expect(at.nameWidth, 'the name readable').toBeGreaterThanOrEqual(Math.min(at.nameFull, 120))
    expect(at.buttons, 'the three window buttons').toHaveLength(3)
    expect(at.buttons[0]!.left, 'the window buttons after the controls').toBeGreaterThanOrEqual(at.controlsRight)
    expect(at.buttons[2]!.right, 'the window buttons before the right sidebar\'s button').toBeLessThanOrEqual(at.toggleLeft)
    // The squares' small lines go before any control; the time square stays.
    if (width < 640) expect(at.small, 'the squares\' small lines are gone').toBe(false)
  }

  // Measured in this window (tk_d5e1af54): at 440 the right group ran 18 px past the controls, at 640 and 800 the name was cut.
  for (const width of [420, 440, 480, 520, 560, 600, 640, 700, 800, 1000, 1200]) {
    test(`at ${width} px the two ends of the title row leave the window name alone`, async ({ win }) => {
      await checkTitleRowAt(win.app, win.page, width)
    })
  }

  test('at 1200 px on a 1024 px display the viewport still measures the 1200 px title row', async ({ win }) => {
    const { app, page } = win
    await app.evaluate(({ BrowserWindow }) => {
      const window = BrowserWindow.getAllWindows()[0]!
      const origSetSize = window.setSize.bind(window)
      window.setSize = (w: number, h: number, animate?: boolean) => origSetSize(Math.min(w, 1024), h, animate)
    })
    await checkTitleRowAt(app, page, 1200)
    expect((await mainBounds(app)).width).toBe(1024)
    expect(await innerW(page)).toBe(1200)
  })
})

test.describe('workspaces', () => {
  const level = (page: Page) => page.locator('[data-level]').getAttribute('data-level')

  test('the workspaces button goes round: chat → workspace → every workspace → chat', async ({ win }) => {
    const { page } = win
    await ready(page)
    const btn = page.getByRole('button', { name: 'Workspaces', exact: true })
    expect(await level(page)).toBe('chat')
    await expect(btn).toHaveAttribute('aria-pressed', 'false')
    for (const want of ['ws', 'all', 'chat']) {
      await btn.click()
      await expect.poll(() => level(page)).toBe(want)
      await expect(btn).toHaveAttribute('aria-pressed', String(want !== 'chat'))
    }
    // Back on the terminal, the keys go to it again.
    await expect(page.getByRole('textbox', { name: 'Terminal input' })).toBeFocused()
  })

  test('Ctrl+Shift+↑ steps out, Ctrl+Shift+↓ and Esc step back in', async ({ win }) => {
    const { page } = win
    await ready(page)
    await page.getByRole('button', { name: 'Window settings' }).click()
    const settings = page.getByRole('complementary', { name: 'Window settings' })
    await settings.getByText('Keys', { exact: true }).click()
    await expect(settings.getByText('back one level in the overview')).toBeVisible()
    await page.keyboard.press('Escape')
    await page.getByRole('textbox', { name: 'Terminal input' }).focus()
    const out = 'ControlOrMeta+Shift+ArrowUp'
    const into = 'ControlOrMeta+Shift+ArrowDown'
    await page.keyboard.press(out)
    await expect.poll(() => level(page)).toBe('ws')
    await page.keyboard.press(out)
    await expect.poll(() => level(page)).toBe('all')
    const breadcrumb = page.getByRole('navigation', { name: 'Where you are' })
    await expect(breadcrumb.getByText('Esc back to the workspace')).toBeVisible()
    await page.keyboard.press(out)               // the top: it stays
    await expect.poll(() => level(page)).toBe('all')
    await page.keyboard.press('Escape')
    await expect.poll(() => level(page)).toBe('ws')
    await expect(breadcrumb.getByText('Esc back to the terminal')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect.poll(() => level(page)).toBe('chat')
    await page.keyboard.press(out)
    await page.keyboard.press(out)
    await expect.poll(() => level(page)).toBe('all')
    await page.keyboard.press(into)
    await expect.poll(() => level(page)).toBe('ws')
    await page.keyboard.press(into)
    await expect.poll(() => level(page)).toBe('chat')
    // At the terminal, Esc is the terminal's own key (vi, less): the window lets it through.
    await page.keyboard.press('Escape')
    expect(await level(page)).toBe('chat')
  })

  test('offline band sits in-flow below the title row and leaves every title button visible and clickable', async ({ win }) => {
    const { page } = win
    await ready(page)
    const downSince = new Date(Date.now() - 5 * 60_000).toISOString()
    await page.route('**/api/terminal/sessions', async (route) => {
      const resp = await route.fetch()
      const data = await resp.json()
      const sessions = (data.sessions ?? []).map((s: Record<string, unknown>) => ({
        ...s,
        stall: { code: 'offline', since: downSince, screen: '', agent_id: String(s.agent_id || 'cc-e2e00001') },
      }))
      await route.fulfill({
        status: resp.status(),
        headers: resp.headers(),
        contentType: 'application/json',
        body: JSON.stringify({ ...data, sessions, network: { down_since: downSince } }),
      })
    })
    try {
      const band = page.locator('[data-stall-band]')
      await expect(band).toBeVisible({ timeout: 10_000 })
      const titleBox = await page.locator('[data-window-title]').boundingBox()
      const bandBox = await band.boundingBox()
      expect(titleBox).not.toBeNull()
      expect(bandBox).not.toBeNull()
      expect(bandBox!.y).toBeGreaterThanOrEqual(titleBox!.y + titleBox!.height - 0.5)
      // Every visible button in the title row stays uncovered by the offline band.
      expect(await uncovered(page, toggle('left')), 'the left button is covered').toBe(true)
      expect(await uncovered(page, toggle('right')), 'the right button is covered').toBe(true)
      const covered = await page.evaluate(() => {
        const bad: string[] = []
        for (const btn of document.querySelectorAll<HTMLElement>('[data-window-title] button')) {
          const r = btn.getBoundingClientRect()
          if (r.width === 0 || r.height === 0) continue
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)
          if (!hit || (!btn.contains(hit) && hit !== btn)) {
            bad.push(btn.getAttribute('aria-label') || btn.getAttribute('title') || btn.textContent?.trim() || 'button')
          }
        }
        return bad
      })
      expect(covered, 'title row buttons covered by offline band').toEqual([])
      // Clicking the left sidebar toggle works normally with the band shown.
      await page.locator(toggle('left')).click()
      await expect(page.getByRole('complementary', { name: 'Left sidebar' })).toBeVisible()
      await page.locator(toggle('left')).click()
      await expect(page.getByRole('complementary', { name: 'Left sidebar' })).toHaveCount(0)
      // Terminal body stays inside the window viewport (never pushed past window.innerHeight).
      const overflow = await page.evaluate(() => {
        const term = document.querySelector<HTMLElement>('.xterm')
        const bodyBottom = term ? term.getBoundingClientRect().bottom : 0
        return { bodyBottom, innerH: window.innerHeight }
      })
      expect(overflow.bodyBottom, 'terminal body overflowed past window height').toBeLessThanOrEqual(overflow.innerH + 1)
      // Right-clicking a tab opens the tab context menu below the tab strip (not overlapping it).
      const tab = page.locator('[data-tab]').first()
      const stripBox = await page.getByRole('tablist', { name: 'Chats' }).boundingBox()
      expect(stripBox).not.toBeNull()
      await tab.click({ button: 'right' })
      const menu = page.locator('[role="menu"]').last()
      await expect(menu).toBeVisible()
      const menuBox = await menu.boundingBox()
      expect(menuBox).not.toBeNull()
      expect(menuBox!.y, 'tab context menu overlapped the tab strip').toBeGreaterThanOrEqual(stripBox!.y + stripBox!.height - 1)
      await page.keyboard.press('Escape')
      await expect(menu).toHaveCount(0)
      // Opening Handovers (when available) leaves the offline band uncovered below the title row.
      const handoversBtn = page.locator('[data-handover-switch]')
      if (await handoversBtn.count() > 0 && await handoversBtn.isVisible()) {
        await handoversBtn.click()
        const bandUncovered = await page.evaluate(() => {
          const el = document.querySelector<HTMLElement>('[data-stall-band]')
          if (!el) return false
          const r = el.getBoundingClientRect()
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)
          return Boolean(hit && (el.contains(hit) || hit === el))
        })
        expect(bandUncovered, 'Handovers covered the offline band').toBe(true)
        await handoversBtn.click()
      }
    } finally {
      await page.unroute('**/api/terminal/sessions')
    }
  })
})
