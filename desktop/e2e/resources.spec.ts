import { test, expect, WINDOWS, expectLine, fullSize, lines, openShell, ready, sessions, typeLine } from './fixtures'

test('saved resource thresholds, gray mode and visibility reach the open terminal window', async ({ win, server }) => {
  const { app, page } = win
  // The two windows and Settings writes are real. A fixed sample keeps the
  // expected colors independent of the runner's load and available sensors.
  await page.route('**/api/monitor/now', (route) => route.fulfill({ json: {
    enabled: true, interval: 5,
    sample: { temp_c: 67.5, cpu: 75, mem_pct: 90, net_rx: 50 * 1024 ** 2 },
    spark: [],
  } }))
  await page.reload()
  await ready(page)
  // Wide enough for the meter: a narrow title row gives its room to the squares.
  await fullSize(app, page)
  const meter = page.getByRole('button', { name: 'System resources' })
  const bars = meter.locator('[data-resource-bar]')
  await expect(meter).toBeVisible()
  await expect(bars).toHaveCount(4)
  await expect(meter.locator('svg')).toHaveCount(4)
  const paint = () => bars.evaluateAll((fills) => fills.map((bar) => getComputedStyle(bar).backgroundColor))
  const [green, yellow, red, gray] = await meter.evaluate((element) => {
    const probe = document.createElement('span')
    element.append(probe)
    try {
      return ['--status-green', '--status-amber', '--status-red', '--text-secondary'].map((token) => {
        probe.style.backgroundColor = `var(${token})`
        return getComputedStyle(probe).backgroundColor
      })
    } finally { probe.remove() }
  })
  expect(new Set([green, yellow, red, gray]).size).toBe(4)
  await expect.poll(paint).toEqual([green, yellow, red, red])
  const heights = await bars.evaluateAll((fills) => fills.map((bar) => (bar as HTMLElement).style.height))
  expect(heights).toEqual(['67.5%', '75%', '90%', '100%'])
  await meter.hover()
  await expect(page.getByText('68 °C')).toBeVisible()
  await expect(page.getByText('Network', { exact: true })).toBeVisible()
  await page.locator('.aqua-screen').hover()
  await expect(page.getByText('68 °C')).toHaveCount(0)
  await meter.focus()
  await expect(page.getByText('68 °C')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByText('68 °C')).toHaveCount(0)

  const opened = app.waitForEvent('window')
  await page.evaluate(() => { window.open('/settings', '_blank') })
  const settings = await opened
  const visibility = settings.getByRole('checkbox', { name: 'Show resource indicators' })
  const colorful = settings.getByRole('checkbox', { name: 'Color resource bars by load' })
  const yellowAt = settings.getByRole('spinbutton', { name: 'Yellow resource threshold' })
  const redAt = settings.getByRole('spinbutton', { name: 'Red resource threshold' })
  const warning = settings.getByRole('checkbox', { name: 'Yellow resource level' })
  const waitSaved = async (action: () => Promise<void>) => {
    const saved = settings.waitForResponse((response) => response.url().endsWith('/api/settings') && response.request().method() === 'POST')
    await action()
    expect((await saved).status()).toBe(200)
  }

  try {
    await expect(visibility).toBeChecked()
    await expect(colorful).toBeChecked()
    await expect(yellowAt).toHaveValue('75')
    await expect(redAt).toHaveValue('90')
    await waitSaved(async () => {
      await yellowAt.fill('50')
      await yellowAt.press('Enter')
    })
    await waitSaved(async () => {
      await redAt.fill('95')
      await redAt.press('Enter')
    })
    await expect.poll(paint).toEqual([yellow, yellow, yellow, red])
    await waitSaved(() => warning.uncheck())
    await expect.poll(paint).toEqual([green, green, green, red])

    await waitSaved(() => colorful.uncheck())
    await expect.poll(paint).toEqual([gray, gray, gray, gray])
    await waitSaved(() => visibility.uncheck())
    await expect(meter).toHaveCount(0)

    await settings.reload()
    await expect(visibility).not.toBeChecked()
    await expect(colorful).not.toBeChecked()
    await expect(yellowAt).toHaveValue('50')
    await expect(redAt).toHaveValue('95')
    await expect(warning).not.toBeChecked()
    await waitSaved(() => visibility.check())
    await expect(meter).toBeVisible()
    await page.reload()
    await expect.poll(paint).toEqual([gray, gray, gray, gray])
  } finally {
    await server.api.post('/api/settings', { data: { values: {
      'terminal.resource_meter': true, 'terminal.resource_color': true,
      'terminal.resource_yellow': 75, 'terminal.resource_red': 90,
      'terminal.resource_yellow_enabled': true,
    } } })
  }
})

/**
 * A click on the meter opens the resources panel over the terminal: the
 * tiles now and the hour's charts. Escape closes it, the keyboard goes
 * back to the meter, and the terminal never gets the key (`cat -v` writes
 * an Escape as «^[»).
 */
test('the resource meter opens its panel; Escape closes it and no Escape byte reaches the terminal', async ({ win }) => {
  test.skip(WINDOWS, 'cat -v is a POSIX tool')
  const { app, page } = win
  const sample = { ts: 1_796_000_000, cpu: 31, load1: 1.25, mem_pct: 62, mem_used: 9e9, mem_total: 16e9, net_rx: 2048, net_tx: 512, temp_c: 55, self_rss: 2e8 }
  await page.route('**/api/monitor/now', (route) => route.fulfill({ json: { enabled: true, interval: 5, sample, spark: [sample], open: [], unseen: 0, ping: null, cost: null } }))
  const series = page.waitForRequest((request) => request.url().includes('/api/monitor/series?range=1h'))
  await page.reload()
  await ready(page)
  await fullSize(app, page)
  await typeLine(page, 'cat -v')
  const input = page.getByRole('textbox', { name: 'Terminal input' })
  const meter = page.getByRole('button', { name: 'System resources' })
  await input.focus()
  await meter.click()
  const panel = page.getByRole('dialog', { name: 'System resources' })
  await expect(panel).toBeVisible()
  await expect(panel.getByText('load 1.25')).toBeVisible()
  await series
  await expect(panel.getByRole('region', { name: 'Over the last' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(panel).toBeHidden()
  await expect(meter).toBeFocused()
  await input.focus()
  await page.keyboard.type('after-panel')
  await page.keyboard.press('Enter')
  await expectLine(page, 'after-panel')
  expect((await lines(page)).filter((l) => l.includes('^[')), 'no Escape byte in the terminal').toEqual([])
  await page.keyboard.press('Control+C')
})

/**
 * «Who is eating»: the resources panel lists the live tabs with their
 * memory (GET /api/terminal/usage, the real route of the harness's
 * server), and an idle tab's sleep button puts it to sleep at once.
 */
test('the resources panel lists the shell tabs by memory, and an idle one goes to sleep from its row', async ({ win, shell, server }) => {
  const { app, page } = win
  const idle = await openShell(server.api, 'e2e-idle')
  await page.reload()
  await ready(page)
  await fullSize(app, page)
  await page.getByRole('button', { name: 'System resources' }).click()
  const panel = page.getByRole('dialog', { name: 'System resources' })
  const list = panel.getByRole('table', { name: 'Terminals by what they use' })
  await expect(list.locator(`[data-usage-row="${shell.id}"]`)).toContainText(shell.label)
  const row = list.locator(`[data-usage-row="${idle.id}"]`)
  await expect(row).toContainText('e2e-idle')
  await expect(row).toContainText(/\d MB|\d GB/)
  await row.getByRole('button', { name: 'Put e2e-idle to sleep' }).click()
  // Idle: no question asked.
  await expect(page.getByRole('dialog', { name: 'Put e2e-idle to sleep' })).toHaveCount(0)
  await expect.poll(async () => (await sessions(server.api)).find((s) => s.id === idle.id)?.asleep, { timeout: 15_000 }).toBe(true)
  // A sleeping tab is no longer live: it leaves the list.
  await expect(row).toHaveCount(0, { timeout: 15_000 })
  await expect(list.locator(`[data-usage-row="${shell.id}"]`)).toBeVisible()
})
