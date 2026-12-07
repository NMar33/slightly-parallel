// Decide before Electron starts. Local X11 evidence comes from the running
// harness and its Xvfb child, independently of inherited suite variables.
const fs = require('node:fs')
const path = require('node:path')

function privateServer(env) {
  if (!/^:\d+$/.test(env.DISPLAY || '') || !env.XAUTHORITY) return
  const argv = pid => fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').split('\0')
  const parent = pid => Number(/^PPid:\s+(\d+)/m.exec(fs.readFileSync(`/proc/${pid}/status`, 'utf8'))?.[1])
  try {
    const pid = Number(fs.readFileSync(`/tmp/.X${env.DISPLAY.slice(1)}-lock`, 'utf8').trim())
    const args = argv(pid)
    const auth = args.indexOf('-auth')
    if (path.basename(fs.readlinkSync(`/proc/${pid}/exe`)) !== 'Xvfb' || !args.includes(env.DISPLAY) ||
        auth < 0 || args[auth + 1] !== env.XAUTHORITY) return
    const wrapper = parent(pid)
    const harnessPid = parent(wrapper)
    const harness = argv(harnessPid)
    const script = path.resolve(fs.readlinkSync(`/proc/${harnessPid}/cwd`), harness[1])
    if (!argv(wrapper).some(arg => path.basename(arg) === 'xvfb-run') ||
        script !== path.join(__dirname, 'run.mjs') || harness[2] !== '--private-x11') return
    for (let ancestor = process.pid; ancestor > 1; ancestor = parent(ancestor)) {
      if (ancestor === wrapper) return pid
    }
  } catch { /* Missing or stale X server or harness. */ }
}

function hostedCI(env) {
  return env.GITHUB_ACTIONS === 'true' && env.RUNNER_ENVIRONMENT === 'github-hosted'
}

function localDisplay(env, platform = process.platform) {
  if (hostedCI(env)) return
  const privateRun = env.SP_E2E_PRIVATE_X11 === '1'
  if (env.SP_E2E_HEADLESS !== '1' && !privateRun && env.SP_E2E_ALLOW_REAL_DISPLAY === '1') return { mode: 'native' }
  if (platform !== 'linux') throw Error('Local native window tests require SP_E2E_ALLOW_REAL_DISPLAY=1.')
  if (env.SP_E2E_HEADLESS === '1' || (!privateRun && env.SP_E2E_VISIBLE !== '1')) return { mode: 'headless' }
  const pid = privateRun && privateServer(env)
  if (pid) return { mode: 'x11', pid }
  throw Error('From desktop/ run: python3 ../scripts/verify.py queue -- npm run e2e:x11')
}

function applyDisplay(env, display) {
  if (!display) return
  for (const key of ['SP_E2E_WAYLAND', 'SP_E2E_DISPLAY_PID', 'SP_E2E_X11_DISPLAY', 'SP_E2E_X11_PID']) delete env[key]
  if (display.mode === 'native') return
  for (const key of ['WAYLAND_DISPLAY', 'WAYLAND_SOCKET', 'ELECTRON_OZONE_PLATFORM_HINT']) delete env[key]
  if (display.mode === 'x11') {
    env.XDG_SESSION_TYPE = 'x11'
    env.SP_E2E_X11_DISPLAY = env.DISPLAY
    env.SP_E2E_X11_PID = String(display.pid)
  } else {
    delete env.DISPLAY
    delete env.XDG_SESSION_TYPE
    env.SP_E2E_HEADLESS = '1'
  }
}

module.exports = { localDisplay, applyDisplay, hostedCI }
