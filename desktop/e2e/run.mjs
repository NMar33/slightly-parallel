// `npm run e2e` in desktop/: the window's end-to-end suite, run by the
// frontend's Playwright (frontend/node_modules), so desktop/ needs no second
// copy of it. NODE_PATH lets the specs import @playwright/test from there.
// Arguments pass through: npm run e2e -- -g "sidebars" --repeat-each 2
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const modules = path.resolve(here, '..', '..', 'frontend', 'node_modules')
const cli = path.join(modules, '@playwright', 'test', 'cli.js')
if (!fs.existsSync(cli)) {
  console.error(`no Playwright at ${cli}: run npm install in frontend/ first`)
  process.exit(2)
}
const privateX11 = process.argv[2] === '--private-x11'
if (privateX11 && process.platform !== 'linux') throw Error('A private X11 run needs Linux and Xvfb.')
const env = { ...process.env, NODE_PATH: [modules, process.env.NODE_PATH].filter(Boolean).join(path.delimiter) }
if (privateX11) {
  delete env.WAYLAND_DISPLAY
  delete env.WAYLAND_SOCKET
  delete env.SP_E2E_HEADLESS
  env.SP_E2E_PRIVATE_X11 = '1'
  env.SP_E2E_NO_GPU = '1'
}
const command = privateX11 ? 'xvfb-run' : process.execPath
const prefix = privateX11 ? ['-a', '--server-args=-screen 0 1920x1080x24', process.execPath] : []
const r = spawnSync(command, [...prefix, cli, 'test', '-c', path.join(here, 'playwright.config.ts'), ...process.argv.slice(privateX11 ? 3 : 2)], {
  stdio: 'inherit',
  env,
})
if (r.error) console.error(privateX11 ? 'Install xvfb and xauth, then run npm run e2e:x11.' : r.error.message)
process.exit(r.status ?? 1)
