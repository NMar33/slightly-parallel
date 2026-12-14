'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const {
  MIN_W, MIN_H, sizeOf, pageUrl, grown, num, parseArgs,
  restoreChoice, shouldPreloadDashboard, readSettingsTwice, isWayland, windowRecord, savedText, readSaved, onScreen, startPlan,
} = require('./lib')

test('growing left moves the window, growing right does not', () => {
  assert.deepEqual(grown(500, 1000, 260, 0), [240, 1260])
  assert.deepEqual(grown(500, 1000, 0, 320), [500, 1320])
  assert.deepEqual(grown(500, 1000, 260, 320), [240, 1580])
  assert.deepEqual(grown(240, 1580, -260, -320), [500, 1000])
})

test('a window never gets narrower than its minimum', () => {
  assert.deepEqual(grown(500, 600, -400, 0), [500 + (600 - MIN_W), MIN_W])
  assert.deepEqual(grown(500, 600, 0, -400), [500, MIN_W])
})

test('a window opens only pages of its own server', () => {
  const base = 'http://127.0.0.1:8123'
  assert.equal(pageUrl(base, '/term?detached=t1'), 'http://127.0.0.1:8123/term?detached=t1')
  assert.equal(pageUrl(base + '/', '/term'), 'http://127.0.0.1:8123/term')
  assert.equal(pageUrl(base, 'http://127.0.0.1:8123/term'), 'http://127.0.0.1:8123/term')
  assert.equal(pageUrl(base, 'http://127.0.0.1:9000/term'), null)
  assert.equal(pageUrl(base, 'https://example.com/'), null)
  assert.equal(pageUrl(base, '//example.com/x'), null)
  assert.equal(pageUrl(base, 'javascript:alert(1)'), null)
  assert.equal(pageUrl(base, 'file:///etc/passwd'), null)
})

test('the size is read and kept above the minimum', () => {
  assert.deepEqual(sizeOf('1200x700'), [1200, 700])
  assert.deepEqual(sizeOf('10x10'), [MIN_W, MIN_H])
  assert.deepEqual(sizeOf('wide'), [1000, 640])
})

test('a number from the page stays inside its range', () => {
  assert.equal(num(260.4, -2000, 2000), 260)
  assert.equal(num(99999, -2000, 2000), 2000)
  assert.equal(num('260', -2000, 2000), 0)
  assert.equal(num(NaN, 0, 10, 5), 5)
})

test('the command line is read', () => {
  const a = parseArgs(['--url=http://127.0.0.1:8141/', '--path=/term?ws=alpha', '--check', '--size', '900x600'])
  assert.deepEqual(a, { url: 'http://127.0.0.1:8141', path: '/term?ws=alpha', size: '900x600', check: true, inspect: false })
  assert.equal(parseArgs([], { SP_URL: 'http://127.0.0.1:9999' }).url, 'http://127.0.0.1:9999')
  // The launcher hoists switches: a bare --url followed by the app folder is not an address.
  assert.equal(parseArgs(['--inspect', '/some/app/folder', '--url=http://127.0.0.1:8123']).url, 'http://127.0.0.1:8123')
})

/* ------------------------------------------------ windows after a restart */

const BASE = 'http://127.0.0.1:8123'
const settings = (value) => ({ groups: [{ name: 'Terminal', settings: [{ key: 'terminal.font_size', value: 13 }, { key: 'terminal.restore_windows', value }] }] })

test('the start setting is read from the server, the default when it says nothing usable', () => {
  assert.equal(restoreChoice(settings('ask')), 'ask')
  assert.equal(restoreChoice(settings('main')), 'main')
  assert.equal(restoreChoice(settings('restore')), 'restore')
  assert.equal(restoreChoice(settings('everything')), 'restore')
  assert.equal(restoreChoice({ groups: [] }), 'restore')
  assert.equal(restoreChoice(null), 'ask')
})

test('restore opens the saved windows, ask holds them, main lets them go', () => {
  const saved = [{ url: BASE + '/term?detached=t1', width: 700, height: 500 }, { url: BASE + '/term?ws=alpha', width: 900, height: 600 }]
  assert.deepEqual(startPlan('restore', saved), { open: saved, ask: [] })
  assert.deepEqual(startPlan('ask', saved), { open: [], ask: saved })
  assert.deepEqual(startPlan('main', saved), { open: [], ask: [] })
  // Nothing saved: nothing to open and nothing to ask.
  assert.deepEqual(startPlan('ask', []), { open: [], ask: [] })
})

test('a window is kept with its address and size, and its place where the platform has one', () => {
  const b = { x: 120.4, y: 80, width: 733, height: 455 }
  assert.deepEqual(windowRecord(BASE + '/term?detached=t1', b, { display: 7 }),
    { url: BASE + '/term?detached=t1', width: 733, height: 455, x: 120, y: 80, display: 7 })
  // Wayland: the desktop places windows, so no place is kept.
  assert.deepEqual(windowRecord(BASE + '/term?ws=alpha', b, { wayland: true, display: 7 }),
    { url: BASE + '/term?ws=alpha', width: 733, height: 455 })
})

test('the saved file is read back, and only pages of this server come out of it', () => {
  const text = savedText([
    { url: BASE + '/term?detached=t1', width: 733, height: 455, x: 10, y: 20, display: 1 },
    { url: BASE + '/term?ws=alpha', width: 10, height: 99999 },
    { url: 'https://example.com/', width: 800, height: 600 },
    { url: 'http://127.0.0.1:9000/term', width: 800, height: 600 },
    { url: BASE + '/term?ws=beta', width: 'wide', height: 600, x: 5 },
    null,
  ])
  assert.deepEqual(readSaved(text, BASE), [
    { url: BASE + '/term?detached=t1', width: 733, height: 455, x: 10, y: 20, display: 1 },
    { url: BASE + '/term?ws=alpha', width: MIN_W, height: 8000 },
    { url: BASE + '/term?ws=beta', width: 900, height: 600 },
  ])
  assert.deepEqual(readSaved('', BASE), [])
  assert.deepEqual(readSaved('{not json', BASE), [])
  assert.deepEqual(readSaved('{"windows": "no"}', BASE), [])
})

test('a saved place off every display now is dropped; the window still opens', () => {
  const displays = [
    { id: 1, workArea: { x: 0, y: 32, width: 1920, height: 1048 } },
    { id: 2, workArea: { x: 1920, y: 0, width: 1280, height: 1024 } },
  ]
  const at = (x, y) => ({ url: BASE + '/term', width: 800, height: 600, x, y, display: 2 })
  assert.deepEqual(onScreen(at(100, 100), displays), at(100, 100))
  assert.deepEqual(onScreen(at(2000, 50), displays), at(2000, 50))
  // The second display is gone: its place is off every display left.
  assert.deepEqual(onScreen(at(2000, 50), displays.slice(0, 1)), { url: BASE + '/term', width: 800, height: 600 })
  // Only a sliver of the title row shows, or the row is above the work area.
  assert.deepEqual(onScreen(at(-760, 100), displays), { url: BASE + '/term', width: 800, height: 600 })
  assert.deepEqual(onScreen(at(100, -30), displays), { url: BASE + '/term', width: 800, height: 600 })
  // A record without a place stays as it is.
  assert.deepEqual(onScreen({ url: BASE + '/term', width: 800, height: 600 }, displays), { url: BASE + '/term', width: 800, height: 600 })
})

test('Wayland is where the command line or the desktop says so, on Linux only', () => {
  assert.equal(isWayland('linux', ['--ozone-platform=wayland'], {}), true)
  assert.equal(isWayland('linux', ['--ozone-platform=x11'], { WAYLAND_DISPLAY: 'wayland-0' }), false)
  assert.equal(isWayland('linux', ['--ozone-platform=headless'], { WAYLAND_DISPLAY: 'wayland-0' }), false)
  assert.equal(isWayland('linux', [], { WAYLAND_DISPLAY: 'wayland-0' }), true)
  assert.equal(isWayland('linux', [], { DISPLAY: ':0' }), false)
  assert.equal(isWayland('linux', [], {}, 'wayland'), true)
  assert.equal(isWayland('darwin', ['--ozone-platform=wayland'], { WAYLAND_DISPLAY: 'x' }), false)
})

const preload = (value) => ({ groups: [{ name: 'Desktop', settings: [{ key: 'desktop.dashboard_preload', value }] }] })
const ROOMY = 8 * 1024 ** 3
const TIGHT = 2 * 1024 ** 3

test('the Dashboard loads at the start only when the settings say so', () => {
  assert.equal(shouldPreloadDashboard(preload('on_launch'), TIGHT), true)
  assert.equal(shouldPreloadDashboard(preload('on_click'), ROOMY), false)
  assert.equal(shouldPreloadDashboard(preload('auto'), ROOMY), true)
  assert.equal(shouldPreloadDashboard(preload('auto'), TIGHT), false)
  // Settings that were read and do not name a choice (an older server, a value it does not know): auto.
  assert.equal(shouldPreloadDashboard({ groups: [] }, ROOMY), true)
  assert.equal(shouldPreloadDashboard(preload('sometimes'), ROOMY), true)
  assert.equal(shouldPreloadDashboard(preload('sometimes'), TIGHT), false)
})

test('settings that could not be read never load the Dashboard ahead: the choice may be on_click', () => {
  for (const unread of [null, undefined, {}, { groups: 'no' }, 'not json']) {
    assert.equal(shouldPreloadDashboard(unread, ROOMY), false)
    assert.equal(shouldPreloadDashboard(unread, TIGHT), false)
  }
})

test('the startup settings are read once more when the first read failed, and only once more', async () => {
  const reader = (...answers) => {
    const calls = { n: 0 }
    return [async () => answers[calls.n++], calls]
  }
  let [read, calls] = reader(preload('on_click'))
  assert.deepEqual(await readSettingsTwice(read), preload('on_click'))
  assert.equal(calls.n, 1)

  ;[read, calls] = reader(null, preload('on_click'))
  const second = await readSettingsTwice(read)
  assert.equal(calls.n, 2)
  assert.equal(shouldPreloadDashboard(second, ROOMY), false)      // the choice is honoured after a failed first read

  ;[read, calls] = reader(null, null, preload('on_launch'))
  assert.equal(await readSettingsTwice(read), null)
  assert.equal(calls.n, 2)
  assert.equal(shouldPreloadDashboard(null, ROOMY), false)
})

/* The Dashboard's view (dashboard.js), with stand-ins for Electron's window and view. */
const { hostDashboard } = require('./dashboard')

function dashboardWorld() {
  const listeners = new Map()
  const loads = []
  const scripts = []
  let at = 'about:blank'
  const contents = {
    on: (name, fn) => { listeners.set(name, [...(listeners.get(name) ?? []), fn]) },
    removeListener: (name, fn) => { listeners.set(name, (listeners.get(name) ?? []).filter((f) => f !== fn)) },
    emit: (name, ...args) => { for (const fn of listeners.get(name) ?? []) fn(...args) },
    loadURL: (url) => new Promise((resolve, reject) => { loads.push({ url, resolve, reject }) }),
    isDestroyed: () => false, isLoadingMainFrame: () => false, getURL: () => at, focus() {}, close() {},
    executeJavaScript: (code) => { scripts.push(code); return Promise.resolve() },
  }
  let visible = true
  const view = { webContents: contents, setVisible: (v) => { visible = v }, getVisible: () => visible, setBounds() {} }
  const win = {
    webContents: { on() {}, session: {}, focus() {} }, on() {}, isDestroyed: () => false,
    getContentBounds: () => ({ width: 800, height: 600 }), contentView: { addChildView() {} },
  }
  const host = hostDashboard(win, 'http://127.0.0.1:8123/term', () => {}, () => {}, () => view)
  /** The load `n` ends: failed, or having reached the entry page. */
  const fail = (n) => loads[n].reject(new Error('ERR_ABORTED'))
  const land = (n) => {
    at = loads[n].url
    contents.emit('did-navigate', {}, at, 200)
    contents.emit('did-finish-load')
    loads[n].resolve()
  }
  const settled = () => new Promise((resolve) => setImmediate(resolve))
  return { host, loads, scripts, fail, land, settled, shown: () => visible }
}

test('a Dashboard opened again while its failed load is still ending is loaded again, once', async () => {
  const w = dashboardWorld()
  w.host.open('tk_0123abcd')
  w.host.show(true, 34)
  assert.equal(w.loads.length, 1)
  // The page has shown its error; the operator goes to the terminal and back before the load's promise settles.
  w.host.show(false, 34)
  w.host.show(true, 34)
  assert.equal(w.loads.length, 1)          // one load at a time
  w.fail(0)
  await w.settled()
  assert.equal(w.loads.length, 2)          // the open that came meanwhile was not dropped
  assert.equal(w.shown(), false)
  assert.equal(w.scripts.length, 0)
  w.land(1)
  await w.settled()
  assert.equal(w.shown(), true)
  assert.equal(w.scripts.length, 1)        // the queued record, delivered once
  assert.match(w.scripts[0], /__spDashboardRecord = "tk_0123abcd"/)
  w.host.show(false, 34)
  w.host.show(true, 34)
  await w.settled()
  assert.equal(w.loads.length, 2)          // ready: no further load
  assert.equal(w.scripts.length, 1)
})

test('a failed Dashboard load is not tried again by itself, only when it is opened again', async () => {
  const w = dashboardWorld()
  w.host.show(true, 34)
  w.fail(0)
  await w.settled()
  assert.equal(w.loads.length, 1)          // nobody asked meanwhile: no loop of retries
  w.host.show(false, 34)
  w.host.show(true, 34)
  assert.equal(w.loads.length, 2)          // the next open retries, as before
  w.host.show(true, 34)
  w.host.show(true, 34)
  w.fail(1)
  await w.settled()
  assert.equal(w.loads.length, 3)          // asked several times during one load: one more load, not three
  w.fail(2)
  await w.settled()
  assert.equal(w.loads.length, 3)
})

const { terminalAgent } = require('./agent-terminal')

test('terminalAgent accepts every canonical agent id prefix and rejects non-ids', () => {
  for (const id of ['cc-1111aaaa', 'codex-2222bbbb', 'oc-3333c4d5', 'cursor-4444dddd', 'ag-5555eeee']) {
    assert.deepEqual(terminalAgent(id), { agent: id, tab: undefined })
    assert.deepEqual(terminalAgent(id, 't1234abcd'), { agent: id, tab: 't1234abcd' })
  }
  for (const bad of ['', 'oc-assigned', 'ag-zzzzzzzz', 'cc-1111AAAA', 'unknown-1111aaaa']) {
    assert.equal(terminalAgent(bad), null)
  }
})

