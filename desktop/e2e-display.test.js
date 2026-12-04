const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const { applyDisplay, localDisplay } = require('./e2e/display.cjs')

const desktop = { DISPLAY: ':99', WAYLAND_DISPLAY: 'wayland-0', WAYLAND_SOCKET: '7',
  XDG_SESSION_TYPE: 'wayland', SP_E2E_WAYLAND: 'wayland-0', SP_E2E_X11_DISPLAY: ':0' }

test('local launches default to headless and discard inherited display endpoints', () => {
  const env = { ...desktop, GITHUB_ACTIONS: 'true' }
  const display = localDisplay(env, 'linux')
  assert.equal(display.mode, 'headless')
  applyDisplay(env, display)
  for (const key of Object.keys(desktop)) assert.equal(env[key], undefined)
})

test('visible or unverified X11 requests are refused with the private harness command', () => {
  for (const flag of ['SP_E2E_VISIBLE', 'SP_E2E_PRIVATE_X11']) {
    assert.throws(() => localDisplay({ ...desktop, [flag]: '1' }, 'linux'), /queue -- npm run e2e:x11/)
  }
})

test('only the harness-owned Xvfb is accepted, with X11 forced and Wayland removed', t => {
  const server = 43, wrapper = 42, harness = 41
  const files = new Map([
    ['/tmp/.X99-lock', String(server)],
    [`/proc/${server}/cmdline`, 'Xvfb\0:99\0-auth\0/auth\0'],
    [`/proc/${wrapper}/cmdline`, '/bin/sh\0/usr/bin/xvfb-run\0'],
    [`/proc/${harness}/cmdline`, `node\0${path.join(__dirname, 'e2e/run.mjs')}\0--private-x11\0`],
    [`/proc/${process.pid}/status`, 'PPid: 42'], [`/proc/${server}/status`, 'PPid: 42'],
    [`/proc/${wrapper}/status`, 'PPid: 41'],
  ])
  t.mock.method(fs, 'readFileSync', f => files.get(f))
  t.mock.method(fs, 'readlinkSync', () => '/usr/bin/Xvfb')
  const env = { ...desktop, SP_E2E_PRIVATE_X11: '1', XAUTHORITY: '/auth' }
  const display = localDisplay(env, 'linux')
  assert.deepEqual(display, { mode: 'x11', pid: server })
  applyDisplay(env, display)
  assert.equal(env.DISPLAY, ':99')
  assert.equal(env.WAYLAND_DISPLAY, undefined)
  assert.equal(env.WAYLAND_SOCKET, undefined)
  assert.equal(env.XDG_SESSION_TYPE, 'x11')
  assert.equal(env.SP_E2E_X11_PID, '43')
  files.set(`/proc/${process.pid}/status`, 'PPid: 1')
  assert.throws(() => localDisplay(env, 'linux'), /e2e:x11/)
})

test('real desktop access needs a separate opt-in, and hosted CI keeps its existing choice', () => {
  for (const platform of ['linux', 'darwin', 'win32']) {
    assert.equal(localDisplay({ ...desktop, SP_E2E_ALLOW_REAL_DISPLAY: '1' }, platform).mode, 'native')
    if (platform !== 'linux') assert.throws(() => localDisplay(desktop, platform), /ALLOW_REAL_DISPLAY/)
    assert.equal(localDisplay({ ...desktop, GITHUB_ACTIONS: 'true', RUNNER_ENVIRONMENT: 'github-hosted' }, platform), undefined)
  }
})
