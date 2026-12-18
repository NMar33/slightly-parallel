import fs from 'node:fs'
import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { _electron, type APIRequestContext, type ElectronApplication, type Page } from '@playwright/test'
import {
  DESKTOP, ELECTRON, PROJECT, ROOT, WINDOWS, catchLinksOut, dashboardPage, expect, expectLine, fullSize, launchArgs, launchEnv, mainTerminalPage, linksOut,
  openShell, printFile, ready, sessionTab, test, typeLine,
} from './fixtures'
import { offsetNow, rowHeight, runPlan } from './scrollProbe'

const dashboardButton = (page: Page) => page.getByRole('button', { name: 'Dashboard', exact: true })
const terminalButton = (page: Page) => page.getByRole('button', { name: 'Terminal', exact: true })
const kanbanLink = (page: Page) => page.getByRole('navigation', { name: 'Views', exact: true })
  .getByRole('link', { name: 'Kanban', exact: true })
const terminalInput = (page: Page) => page.locator('.aqua-screen').getByRole('textbox', { name: 'Terminal input' })
const windowCount = (app: ElectronApplication) => app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length)

async function setDashboardPolicy(api: APIRequestContext, choice: string) {
  const response = await api.post('/api/settings', { data: { values: { 'desktop.dashboard_preload': choice } } })
  expect(response.ok(), await response.text()).toBeTruthy()
}

async function switchSide(app: ElectronApplication, page: Page, name: 'Dashboard' | 'Terminal') {
  await (name === 'Dashboard' ? dashboardButton(page) : terminalButton(page)).click()
  await expect.poll(() => app.evaluate(({ BrowserWindow }) =>
    BrowserWindow.getAllWindows()[0]?.contentView.children.some((view) => (
      'webContents' in view && view.webContents !== BrowserWindow.getAllWindows()[0]?.webContents && view.getVisible()
    )),
  )).toBe(name === 'Dashboard')
}

async function terminalLink(page: Page, text: string, button: 'left' | 'right' = 'left') {
  const y = await page.locator('.aqua-screen .xterm-rows > div').evaluateAll((rows, text) => {
    const row = rows.find((el) => el.textContent?.trim() === text)
    if (!row) throw new Error('No terminal row for ' + text)
    const box = row.getBoundingClientRect()
    return box.y + box.height / 2
  }, text)
  const cell = await page.locator('.aqua-screen .xterm-screen').boundingBox()
  if (!cell) throw new Error('No xterm screen')
  const x = cell.x + 16
  await page.mouse.move(x, y - 20)
  await page.mouse.move(x, y)
  await page.mouse.click(x, y, { button })
}

test('the dashboard and terminal switch without reloading and keep both documents and their state', async ({ win, shell, server }) => {
  const { page, app } = win
  await expect(dashboardButton(page)).toBeVisible()
  await ready(page)
  await fullSize(app, page)
  const other = await openShell(server.api, 'dashboard-test-second')
  await expect(sessionTab(page, other.id)).toBeVisible()
  await sessionTab(page, other.id).click()
  await expect(sessionTab(page, other.id)).toHaveAttribute('aria-selected', 'true')
  // The fresh terminal's input comes online only after its socket attaches.
  await ready(page)
  if (!WINDOWS) {
    // Match a wide macOS CI hostname prompt (~72 columns) so the typed draft
    // wraps across two rows at 19 px (87 columns) on Linux as well as macOS.
    await typeLine(page, "PS1='long-macos-ci-hostname-wrapping-draft-at-19px-0123456789:shell runner$ '")
    await expectLine(page, /^long-macos-ci-hostname-.*:shell runner\$$/)
  }
  const file = path.join(ROOT, 'work', 'dashboard-scroll.txt')
  fs.writeFileSync(file, Array.from({ length: 240 }, (_, i) => 'L' + String(i + 1).padStart(5, '0') + ' terminal history').join('\n') + '\n')
  await typeLine(page, printFile(file))
  await expectLine(page, 'L00240 terminal history')
  await terminalInput(page).focus()
  const originalInput = await terminalInput(page).elementHandle()
  await page.keyboard.type('echo held-input-across-dashboard')
  // Wait for the shell to echo the whole draft (including its wrap onto a
  // second row at 19 px) before sampling `bottom`, so a late echo cannot shift
  // `bottom` by one row height while the reader opens.
  await expect.poll(async () =>
    await page.locator('.aqua-screen .xterm-rows > div').evaluateAll((els) =>
      els.map((e) => (e.textContent ?? '').replace(/\u00a0/g, ' ')).join('')),
  ).toContain('held-input-across-dashboard')
  const bottom = await offsetNow(page)
  expect(bottom).not.toBeNull()
  const delta = 4 - await rowHeight(page)
  // Use a sub-row position and let tmux's reader catch up before switching.
  await runPlan(page, [[{ dy: delta }]], 5)
  if (other.backend === 'tmux') await expect(page.locator('.sp-reader')).toBeVisible()
  await expect.poll(async () => await offsetNow(page) ?? Number.NaN).toBeCloseTo(bottom! + delta, 0)
  const terminalScroll = await offsetNow(page)
  expect(terminalScroll).not.toBeNull()
  expect(terminalScroll!).toBeLessThan(bottom!)
  const terminalDocument = await page.evaluate(() => performance.timeOrigin)
  await switchSide(app, page, 'Dashboard')
  const dash = await dashboardPage(app, page)
  const dashboardDocument = await kanbanLink(dash).evaluate(() => performance.timeOrigin)
  await kanbanLink(dash).click()
  await expect(dash.getByRole('heading', { name: 'Kanban' })).toBeVisible()
  const board = dash.getByRole('navigation', { name: 'Boards' })
  const boardChoice = board.getByRole('button', { name: 'beta-corp', exact: true })
  await boardChoice.click()
  const filter = dash.locator('[title^="Show only important tasks"]')
  await filter.click()
  await expect(filter).toHaveAttribute('aria-pressed', 'true')
  const scroller = dash.locator('main .overflow-x-auto').first()
  const scrollLeft = await scroller.evaluate((el) => { el.scrollLeft = 100; return el.scrollLeft })
  expect(scrollLeft).toBeGreaterThan(0)
  const route = await board.evaluate(() => location.href)

  await switchSide(app, page, 'Terminal')
  await expect(sessionTab(page, other.id)).toHaveAttribute('aria-selected', 'true')
  await expect(sessionTab(page, shell.id)).toHaveAttribute('aria-selected', 'false')
  await expect.poll(() => offsetNow(page)).toBe(terminalScroll)
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(terminalDocument)
  await expect.poll(() => originalInput.evaluate((el) => document.activeElement === el)).toBe(true)
  await page.keyboard.press('Enter')
  await expectLine(page, 'held-input-across-dashboard')

  await switchSide(app, page, 'Dashboard')
  await expect(filter).toHaveAttribute('aria-pressed', 'true')
  expect(await scroller.evaluate((el) => el.scrollLeft)).toBe(scrollLeft)
  expect(await board.evaluate(() => location.href)).toBe(route)
  expect(await board.evaluate(() => performance.timeOrigin)).toBe(dashboardDocument)
  expect(await windowCount(app)).toBe(1)
})

test('record links enter the dashboard and external terminal links still reach the browser', async ({ win, server }) => {
  const { app, page } = win
  await expect(dashboardButton(page)).toBeVisible()
  await ready(page)
  await fullSize(app, page)
  const made = await server.api.post('/api/tasks', {
    data: { project: PROJECT, title: 'Dashboard link task', status: 'todo', actor: 'operator' },
  })
  expect(made.ok(), await made.text()).toBeTruthy()
  const task: string = (await made.json()).metadata.id
  const note = 'nt_8ce63585'
  const external = 'https://example.invalid/dashboard-link'
  const file = path.join(ROOT, 'work', 'dashboard-links.txt')
  fs.writeFileSync(file, [task, note, external, 'dashboard links printed', ''].join('\n'))
  await typeLine(page, printFile(file))
  await expectLine(page, 'dashboard links printed')
  await terminalLink(page, task)
  await page.getByRole('button', { name: 'Open on the board' }).click()
  await expect(terminalButton(page)).toBeVisible()
  const dash = await dashboardPage(app, page)
  const dashboardDocument = await kanbanLink(dash).evaluate(() => performance.timeOrigin)
  await expect(dash.getByRole('dialog', { name: 'Edit task' }).getByLabel('Title', { exact: true })).toHaveValue('Dashboard link task')
  expect(await kanbanLink(dash).evaluate(() => location.pathname + location.search)).toContain('/kanban?task=' + task)

  await terminalButton(page).click()
  await terminalLink(page, note)
  await page.getByRole('button', { name: 'Open on the Notes page' }).click()
  await expect(terminalButton(page)).toBeVisible()
  expect(await kanbanLink(dash).evaluate(() => location.pathname + location.search)).toContain('/notes?note=' + note)
  await expect(dash.getByText('UI test note from cli', { exact: true }).first()).toBeVisible()
  expect(await kanbanLink(dash).evaluate(() => performance.timeOrigin)).toBe(dashboardDocument)

  await terminalButton(page).click()
  await terminalLink(page, external, 'right')
  await page.getByRole('menuitem', { name: 'Open', exact: true }).click()
  await expect.poll(() => linksOut(app)).toEqual([external])
  await expect(dashboardButton(page)).toBeVisible()
  expect(await windowCount(app)).toBe(1)
})

test('the main window reopens on the side last shown in on_click mode', async ({ server }) => {
  await setDashboardPolicy(server.api, 'on_click')
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-dashboard-window-profile-'))
  const start = () => _electron.launch({ executablePath: ELECTRON, args: launchArgs(userData), env: launchEnv(), timeout: 30_000 })
  let app: Awaited<ReturnType<typeof start>> | undefined
  try {
    app = await start()
    const initial = await mainTerminalPage(app)
    await expect(dashboardButton(initial)).toBeVisible()
    expect(await dashboardViews(app)).toEqual([])
    await dashboardButton(initial).click()
    await expect(terminalButton(initial)).toBeVisible()
    await app.close()
    app = await start()
    const restored = await mainTerminalPage(app)
    await expect(terminalButton(restored)).toBeVisible()
    await expect(kanbanLink(await dashboardPage(app, restored))).toBeVisible()
    await terminalButton(restored).click()
    await expect(dashboardButton(restored)).toBeVisible()
    await app.close()
    app = await start()
    await expect(dashboardButton(await mainTerminalPage(app))).toBeVisible()
  } finally {
    await app?.close().catch(() => {})
    fs.rmSync(userData, { recursive: true, force: true })
    await setDashboardPolicy(server.api, 'auto')
  }
})

test('the dashboard cannot access the terminal document or the native bridge', async ({ bare }) => {
  const { app, page } = bare
  await switchSide(app, page, 'Dashboard')
  const dash = await dashboardPage(app, page)
  const link = kanbanLink(dash)
  await expect(link).toBeVisible()
  expect(await link.evaluate(() => 'spWindow' in window)).toBe(false)
  expect(await link.evaluate(() => ({
    parentIsSelf: window.parent === window,
    topIsSelf: window.top === window,
    opener: window.opener === null,
    parentBridge: 'spWindow' in window.parent,
    topBridge: !!window.top && 'spWindow' in window.top,
    terminalDocument: !!window.parent.document.querySelector('[data-aqua-frame]'),
  }))).toEqual({
    parentIsSelf: true, topIsSelf: true, opener: true,
    parentBridge: false, topBridge: false, terminalDocument: false,
  })
  expect(await windowCount(app)).toBe(1)
})

test('native navigation keeps cross-origin form bodies out of both views', async ({ bare }) => {
  const { app, page } = bare
  await switchSide(app, page, 'Dashboard')
  const dash = await dashboardPage(app, page)
  const requests: string[] = []
  for (const [index, source] of [page, dash].entries()) {
    const destination = 'https://example.invalid/native-post-' + index
    await app.context().route(destination, async (route) => {
      requests.push(route.request().method())
      await route.fulfill({ status: 200, body: 'navigation probe' })
    })
    const before = source.url()
    await source.evaluate((action) => {
      const form = document.createElement('form')
      form.method = 'POST'
      form.action = action
      document.body.append(form)
      form.submit()
    }, destination)
    await expect.poll(() => linksOut(app)).toContain(destination)
    expect(source.url()).toBe(before)
  }
  expect(requests).toEqual([])
})

test('native navigation handles meta refresh in both views', async ({ bare }) => {
  const { app, page } = bare
  await switchSide(app, page, 'Dashboard')
  const dash = await dashboardPage(app, page)
  for (const [index, source] of [page, dash].entries()) {
    const before = source.url()
    const destination = 'https://example.invalid/native-refresh-' + index
    await app.context().route(destination, (route) => route.fulfill({ status: 200, body: 'navigation probe' }))
    await source.evaluate((url) => {
      const meta = document.createElement('meta')
      meta.httpEquiv = 'refresh'
      meta.content = '0; url=' + url
      document.head.append(meta)
    }, destination)
    await expect.poll(() => linksOut(app)).toContain(destination)
    expect(source.url()).toBe(before)
  }
})

test('native navigation rejects script, data and file URLs', async ({ bare }) => {
  const { app, page } = bare
  await switchSide(app, page, 'Dashboard')
  const dash = await dashboardPage(app, page)
  const file = path.join(ROOT, 'work', 'navigation-probe.html')
  fs.writeFileSync(file, '<title>Local navigation probe</title>')
  const fileUrl = pathToFileURL(file).href
  for (const source of [page, dash]) {
    const before = source.url()
    const result = await source.evaluate(() => new Promise<string>((resolve) => {
      const attribute = 'data-script-link-probe'
      const observer = new MutationObserver(() => {
        if (document.documentElement.hasAttribute(attribute)) resolve('script ran')
      })
      observer.observe(document.documentElement, { attributes: true, attributeFilter: [attribute] })
      document.addEventListener('securitypolicyviolation', (event) => {
        if (event.effectiveDirective.startsWith('script-src')) resolve('script blocked')
      }, { once: true })
      const link = document.createElement('a')
      link.href = 'javascript:void(document.documentElement.setAttribute("data-script-link-probe","ran"))'
      document.body.append(link)
      link.click()
      setTimeout(() => resolve('no result'), 1500)
    }))
    expect(result).toBe('script blocked')
    for (const url of ['data:text/html,Navigation%20probe', fileUrl]) {
      await source.evaluate((target) => { window.open(target, '_blank', 'noopener'); location.assign(target) }, url)
      expect(source.url()).toBe(before)
    }
  }
  expect(await linksOut(app)).toEqual([])
  expect(await windowCount(app)).toBe(1)
})

async function listen(server: Server) {
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  return 'http://127.0.0.1:' + (server.address() as AddressInfo).port
}

const dashboardViews = (app: ElectronApplication) => app.evaluate(({ BrowserWindow, webContents }) => {
  const win = BrowserWindow.getAllWindows()[0]!
  return webContents.getAllWebContents().filter((contents) => contents !== win.webContents).map(({ id }) => ({
    id,
    visible: win.contentView.children.some((view) =>
      'webContents' in view && view.webContents.id === id && view.getVisible()),
  }))
})

test('first open shows loading, and returning to Terminal before it finishes keeps Dashboard hidden', async ({ server }) => {
  await setDashboardPolicy(server.api, 'on_click')
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-dashboard-loading-'))
  let app: ElectronApplication | undefined
  try {
    app = await _electron.launch({ executablePath: ELECTRON, args: launchArgs(userData), env: launchEnv(), timeout: 30_000 })
    const page = await mainTerminalPage(app)
    await expect(dashboardButton(page)).toBeVisible()
    expect(await dashboardViews(app)).toEqual([])
    await app.evaluate(({ BrowserWindow }, url) => {
      BrowserWindow.getAllWindows()[0]!.webContents.session.webRequest.onBeforeRequest({ urls: [url + '/*'] }, (details, callback) => {
        if (details.url === url + '/' && details.resourceType === 'mainFrame') {
          Reflect.set(globalThis, 'releaseDashboardRequest', () => callback({}))
        } else callback({})
      })
    }, server.url)

    await dashboardButton(page).click()
    await expect(page.getByText('Loading Dashboard…', { exact: true })).toBeVisible()
    const nativeApp = app
    await expect.poll(() => nativeApp.evaluate(() => Reflect.has(globalThis, 'releaseDashboardRequest'))).toBe(true)
    const [first] = await dashboardViews(app)
    expect(first?.visible).toBe(false)

    await switchSide(app, page, 'Terminal')
    await app.evaluate(() => Reflect.get(globalThis, 'releaseDashboardRequest')())
    const dash = await dashboardPage(app, page)
    await expect(kanbanLink(dash)).toHaveCount(1)
    expect(await dashboardViews(app)).toEqual([first])

    await switchSide(app, page, 'Dashboard')
    expect(await dashboardViews(app)).toEqual([{ id: first?.id, visible: true }])
    await expect(kanbanLink(dash)).toBeVisible()

    await dash.goto(server.url + '/settings')
    const policy = dash.getByRole('combobox', { name: 'Open Dashboard', exact: true })
    await expect(policy).toHaveValue('on_click')
    await expect(policy.locator('option')).toHaveText(['auto', 'on_launch', 'on_click'])
  } finally {
    await app?.close().catch(() => {})
    fs.rmSync(userData, { recursive: true, force: true })
    await setDashboardPolicy(server.api, 'auto')
  }
})

const DASHBOARD_STATE_TIMEOUT_MS = 5000

/**
 * The Dashboard page as it stood when the queued record's window did not
 * open, for the failure's attachment. On Windows (run 47473867638) the page
 * was at «/» showing «Loading tasks» ten seconds after its load, and the
 * trace of an Electron page holds none of its requests: whether the task list
 * was asked for, answered or still on its way could not be told.
 */
function watchDashboard(dash: Page) {
  const trouble: string[] = []
  const asked = new Map<object, { path: string; at: number }>()
  const origin = Date.now()
  const api = (url: string) => { const at = url.indexOf('/api/'); return at < 0 ? '' : url.slice(at) }
  dash.on('pageerror', (error) => trouble.push(`uncaught: ${error.stack ?? error.message}`))
  dash.on('console', (message) => { if (message.type() === 'error') trouble.push(`console.error: ${message.text()}`) })
  dash.on('crash', () => trouble.push('the renderer process crashed'))
  dash.on('request', (request) => { const path = api(request.url()); if (path) asked.set(request, { path, at: Date.now() - origin }) })
  dash.on('requestfinished', (request) => { asked.delete(request) })
  dash.on('requestfailed', (request) => {
    const path = api(request.url())
    if (path) trouble.push(`request failed: ${path} (${request.failure()?.errorText ?? 'no reason'})`)
    asked.delete(request)
  })
  return async () => {
    let timer: ReturnType<typeof setTimeout> | undefined
    const stuck = new Promise<{ unreadable: string }>((resolve) => {
      timer = setTimeout(() => resolve({ unreadable: `the page did not answer in ${DASHBOARD_STATE_TIMEOUT_MS} ms` }), DASHBOARD_STATE_TIMEOUT_MS)
    })
    const seen = await Promise.race([dash.evaluate(() => ({
      url: location.href,
      readyState: document.readyState,
      visibility: document.visibilityState,
      record: String(Reflect.get(window, '__spDashboardRecord') ?? ''),
      text: (document.body?.innerText ?? '').slice(0, 2000),
      // Every request of the page since it loaded that has an answer: when it began, how long it took, its status.
      answered: (performance.getEntriesByType('resource') as PerformanceResourceTiming[])
        .filter((entry) => entry.name.includes('/api/'))
        .map((entry) => ({
          path: entry.name.slice(entry.name.indexOf('/api/')), start: Math.round(entry.startTime),
          ms: Math.round(entry.duration), status: entry.responseStatus,
        })),
      now: Math.round(performance.now()),
    })).catch((failure: unknown) => ({ unreadable: String(failure) })), stuck])
    clearTimeout(timer)
    return {
      ...seen,
      // Asked since the test took the page and not answered yet: the path and how long ago (ms).
      waiting: [...asked.values()].map(({ path, at }) => ({ path, for_ms: Date.now() - origin - at })),
      renderer: trouble,
    }
  }
}

test('a failed first Dashboard load retries in the same view and delivers its queued record once', async ({ server }, info) => {
  await setDashboardPolicy(server.api, 'on_click')
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-dashboard-retry-'))
  let app: ElectronApplication | undefined
  try {
    const task = await server.api.post('/api/tasks', {
      data: { project: PROJECT, title: 'Dashboard record after a failed load', status: 'todo', actor: 'operator' },
    })
    expect(task.ok(), await task.text()).toBeTruthy()
    const id: string = (await task.json()).metadata.id
    app = await _electron.launch({ executablePath: ELECTRON, args: launchArgs(userData), env: launchEnv(), timeout: 30_000 })
    const page = await mainTerminalPage(app)
    await expect(dashboardButton(page)).toBeVisible()
    await app.evaluate(({ app, BrowserWindow }, url) => {
      const state = { requests: 0, errors: 0, records: 0 }
      Reflect.set(globalThis, 'dashboardRetryProbe', state)
      app.on('web-contents-created', (_event, contents) => {
        const execute = contents.executeJavaScript.bind(contents)
        contents.executeJavaScript = (code, ...args) => {
          if (code.includes('window.__spDashboardRecord =')) state.records++
          return execute(code, ...args)
        }
      })
      const requests = BrowserWindow.getAllWindows()[0]!.webContents.session.webRequest
      const entry = url + '/'
      const scope = { urls: [url + '/*'] }
      requests.onBeforeRequest(scope, (details, callback) => {
        const main = details.url === entry && details.resourceType === 'mainFrame'
        callback({ cancel: main && ++state.requests === 1 })
      })
      requests.onErrorOccurred(scope, (details) => {
        if (details.url === entry && details.resourceType === 'mainFrame') state.errors++
      })
    }, server.url)
    const nativeApp = app
    const probe = () => nativeApp.evaluate(() => Reflect.get(globalThis, 'dashboardRetryProbe') as {
      requests: number; errors: number; records: number
    })

    await page.evaluate((record) => Reflect.get(window, 'spWindow').openDashboardRecord(record), id)
    await dashboardButton(page).click()
    await expect.poll(async () => (await probe()).errors).toBe(1)
    const [first] = await dashboardViews(app)
    expect(first?.visible).toBe(false)
    expect((await probe()).records).toBe(0)

    await switchSide(app, page, 'Terminal')
    await dashboardButton(page).click()
    await expect.poll(async () => (await probe()).requests).toBe(2)
    const dash = await dashboardPage(app, page)
    const dashboardState = watchDashboard(dash)
    try {
      await expect(dash.getByRole('dialog', { name: 'Edit task' }).getByLabel('Title', { exact: true }))
        .toHaveValue('Dashboard record after a failed load')
    } catch (error) {
      await info.attach('Dashboard page when the queued record did not open', {
        body: JSON.stringify({ ...await dashboardState(), probe: await probe().catch(() => 'unreadable') }, null, 2),
        contentType: 'application/json',
      })
      throw error
    }
    await expect.poll(() => dashboardViews(nativeApp)).toEqual([{ id: first?.id, visible: true }])
    await switchSide(app, page, 'Terminal')
    await switchSide(app, page, 'Dashboard')
    expect(await probe()).toEqual({ requests: 2, errors: 1, records: 1 })
  } finally {
    await app?.close().catch(() => {})
    fs.rmSync(userData, { recursive: true, force: true })
    await setDashboardPolicy(server.api, 'auto')
  }
})

const FOUR_GIB = 4 * 1024 ** 3
for (const choice of [undefined, 'auto', 'on_launch', 'on_click']) {
  for (const [position, bytes] of Object.entries({ below: FOUR_GIB - 1, at: FOUR_GIB, above: FOUR_GIB + 1 })) {
    test(`Dashboard startup with ${choice ?? 'default'} and memory ${position} 4 GiB`, async () => {
      const appServer = createServer((req, res) => {
        if (req.url === '/fixture.js') {
          res.writeHead(200, { 'content-type': 'application/javascript' }).end(
            'document.querySelector("button").onclick = () => window.spWindow.setDashboardView(true, 34)',
          )
          return
        }
        res.writeHead(200, { 'content-type': 'text/html' }).end(req.url === '/term'
          ? '<button>Dashboard</button><script src="/fixture.js"></script>'
          : '<title>Dashboard</title>')
      })
      const origin = await listen(appServer)
      const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-dashboard-policy-'))
      let app: ElectronApplication | undefined
      try {
        const entry = path.join(userData, 'electron.cjs')
        const settings = { groups: [{ settings: choice ? [{ key: 'desktop.dashboard_preload', value: choice }] : [] }] }
        // Isolate the policy matrix from the native network service starting up.
        fs.writeFileSync(entry, `
          const { net } = require('electron')
          const fetch = net.fetch.bind(net)
          const probe = globalThis.dashboardSettingsProbe = { requests: 0, reads: 0 }
          net.fetch = async (url, options) => {
            if (url !== ${JSON.stringify(origin + '/api/settings')}) return fetch(url, options)
            probe.requests++
            return {
              ok: true,
              json: async () => {
                probe.reads++
                return ${JSON.stringify(settings)}
              },
            }
          }
          require('node:os').freemem = () => ${bytes}
          require(${JSON.stringify(path.join(DESKTOP, 'main.js'))})
        `)
        const args = launchArgs(userData).map((arg) => arg === DESKTOP ? entry : arg.startsWith('--url=') ? '--url=' + origin : arg)
        app = await _electron.launch({ executablePath: ELECTRON, args, env: launchEnv(), timeout: 30_000 })
        const page = await mainTerminalPage(app)
        await page.waitForLoadState('domcontentloaded')
        const preload = choice === 'on_launch' || ((choice ?? 'auto') === 'auto' && position === 'above')
        const nativeApp = app
        if (!preload) expect(await dashboardViews(app)).toEqual([])
        await expect.poll(() => nativeApp.evaluate(() => Reflect.get(globalThis, 'dashboardSettingsProbe')))
          .toEqual({ requests: 1, reads: 1 })
        await expect.poll(async () => (await dashboardViews(nativeApp)).map(({ visible }) => visible)).toEqual(preload ? [false] : [])
        const initialViews = await dashboardViews(app)

        await switchSide(app, page, 'Dashboard')
        const shown = await dashboardViews(app)
        expect(shown).toHaveLength(1)
        expect(shown[0]?.visible).toBe(true)
        if (preload) expect(shown[0]?.id).toBe(initialViews[0]?.id)
      } finally {
        await app?.close().catch(() => {})
        appServer.closeAllConnections()
        appServer.close()
        fs.rmSync(userData, { recursive: true, force: true })
      }
    })
  }
}

test('native navigation checks each redirect in both views and a same-origin popup', async () => {
  const requests: string[] = []
  const foreignServer = createServer((req, res) => { requests.push(req.url ?? ''); res.end('navigation probe') })
  const foreign = await listen(foreignServer)
  const hops: string[] = []
  const appServer = createServer((req, res) => {
    const match = /^\/chain\/(\d+)\/(first|second)$/.exec(req.url ?? '')
    if (match) {
      hops.push(req.url!)
      res.writeHead(match[2] === 'first' ? 302 : 307, {
        location: match[2] === 'first' ? '/chain/' + match[1] + '/second' : foreign + '/target/' + match[1],
      }).end()
      return
    }
    if (req.url === '/api/settings') {
      res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({
        groups: [{ settings: [{ key: 'desktop.dashboard_preload', value: 'on_launch' }] }],
      }))
      return
    }
    res.writeHead(200, { 'content-type': 'text/html' }).end('<title>Navigation test</title>')
  })
  const origin = await listen(appServer)
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-native-navigation-'))
  let app: ElectronApplication | undefined
  try {
    const args = launchArgs(userData).map((arg) => arg.startsWith('--url=') ? '--url=' + origin : arg)
    app = await _electron.launch({ executablePath: ELECTRON, args, env: launchEnv(), timeout: 30_000 })
    await catchLinksOut(app)
    const page = await mainTerminalPage(app)
    const dash = await dashboardPage(app, page)
    for (const [index, source] of [page, dash, page].entries()) {
      const before = source.url()
      await source.evaluate(({ target, popup }) => {
        if (popup) window.open(target, '_blank', 'noopener')
        else location.assign(target)
      }, { target: origin + '/chain/' + index + '/first', popup: index === 2 })
      await expect.poll(() => linksOut(app!)).toContain(foreign + '/target/' + index)
      expect(source.url()).toBe(before)
    }
    expect(hops).toEqual([0, 1, 2].flatMap((i) => ['/chain/' + i + '/first', '/chain/' + i + '/second']))
    expect(requests).toEqual([])
    await expect.poll(() => windowCount(app!)).toBe(1)
  } finally {
    await app?.close().catch(() => {})
    appServer.close()
    foreignServer.close()
    fs.rmSync(userData, { recursive: true, force: true })
  }
})

test('Dashboard opens below the offline band instead of staying on Loading Dashboard', async ({ win, shell }) => {
  const { page, app } = win
  await expect(dashboardButton(page)).toBeVisible()
  await ready(page)
  await fullSize(app, page)
  const routePattern = '**/api/terminal/sessions'
  await page.route(routePattern, async (route) => {
    const resp = await route.fetch()
    const body = await resp.json()
    body.network = { down_since: new Date(Date.now() - 120_000).toISOString() }
    if (Array.isArray(body.sessions)) {
      body.sessions = body.sessions.map((s: Record<string, unknown>) =>
        s.id === shell.id ? { ...s, stall: { code: 'offline', since: body.network.down_since, screen: '', agent_id: '' } } : s,
      )
    }
    await route.fulfill({ response: resp, json: body })
  })
  try {
    const band = page.locator('[data-stall-band]')
    await expect(band).toBeVisible({ timeout: 15_000 })
    const bandBox = await band.boundingBox()
    expect(bandBox).not.toBeNull()
    const bandBottom = bandBox!.y + bandBox!.height
    expect(bandBottom).toBeGreaterThan(34)

    await switchSide(app, page, 'Dashboard')
    const dashBounds = await app.evaluate(({ BrowserWindow }) => {
      const win0 = BrowserWindow.getAllWindows()[0]
      const child = win0?.contentView.children.find((v) => 'webContents' in v && v.webContents !== win0.webContents)
      return child ? { visible: child.getVisible(), y: child.getBounds().y, height: child.getBounds().height } : null
    })
    expect(dashBounds).not.toBeNull()
    expect(dashBounds!.visible).toBe(true)
    expect(dashBounds!.y).toBeGreaterThanOrEqual(Math.floor(bandBottom))
    expect(dashBounds!.height).toBeGreaterThan(100)

    await switchSide(app, page, 'Terminal')
  } finally {
    await page.unroute(routePattern)
  }
})
