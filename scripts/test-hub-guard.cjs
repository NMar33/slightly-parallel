// Shared by npm scripts and by the underlying tools' config entry points.
const fs = require('node:fs')
const path = require('node:path')
function guard(kind, args = process.argv.slice(2)) {
  if (process.env.GITHUB_ACTIONS === 'true' || process.env.VERIFY_HUB_SLOT) return
  // Playwright reloads the config in its IPC worker with internal arguments.
  // The runner has already checked the user's test selection before forking.
  if (kind === 'playwright' && process.send && process.env.TEST_WORKER_INDEX !== undefined) return
  if (args.some(arg => ['--list', '--help', '--version'].includes(arg))) return
  // Accept only file selections and known modifiers. A second positional
  // argument can select a whole directory even when the first is a spec.
  const selections = []
  let focused = kind !== 'build' && kind !== 'bench'
  const flags = new Set(['--run', '--watch', '--headed', '--ui', '--quiet', '--silent'])
  const takesValue = new Set(['--grep', '-g', '--testNamePattern', '-t', '--project', '--reporter', '--config', '-c', '--output'])
  for (let i = 0; i < args.length; i++) {
    const arg = args[i]
    if (i === 0 && ['run', 'test', 'watch'].includes(arg)) continue
    const [flag, inline] = arg.split('=', 2)
    if (['--workers', '--maxWorkers', '--minWorkers', '-j'].includes(flag)) {
      if (!/^[1-4]$/.test(inline ?? args[++i] ?? '')) focused = false
    } else if (takesValue.has(flag)) {
      if (inline === undefined) i++
    } else if (!flags.has(arg)) {
      if (!/^[\w./ @-]+\.(test|spec)\.[cm]?[jt]sx?(?::\d+)?$/.test(arg)) focused = false
      selections.push(arg)
    }
  }
  if (focused && selections.length > 0 && selections.length <= 4) return
  const hub = path.relative(process.cwd(), path.join(__dirname, 'verify.py'))
  const commands = { build: 'npm run build', vitest: 'npm test', desktop: 'npm test', playwright: 'npm run e2e', bench: 'npm run bench' }
  throw new Error('Heavy local run. Use the machine test hub:\n  python ' + JSON.stringify(hub) + ' queue -- ' + commands[kind])
}

/** A run folder's name, as frontend/tests/e2e/testRun.ts makes it: the
 *  run's local start time and the runner's pid. */
const RUN = /^\d{8}-\d{6}-\d+$/
const KEEP_MS = 24 * 3600_000

function runFolder(base, env, now) {
  if (env.SP_E2E_RUN_ID) return path.join(base, env.SP_E2E_RUN_ID)
  const two = n => String(n).padStart(2, '0')
  const id = `${now.getFullYear()}${two(now.getMonth() + 1)}${two(now.getDate())}-` +
    `${two(now.getHours())}${two(now.getMinutes())}${two(now.getSeconds())}-${process.pid}`
  // Run folders older than a day go when a new run starts.
  let names = []
  try { names = fs.readdirSync(base) } catch { /* no runs yet */ }
  for (const name of names) {
    if (!RUN.test(name)) continue
    const dir = path.join(base, name)
    try {
      if (now.getTime() - fs.statSync(dir).mtimeMs > KEEP_MS) fs.rmSync(dir, { recursive: true, force: true })
    } catch { /* another run removed it */ }
  }
  return path.join(base, id)
}

/**
 * The window's unit tests (node --test) print what Node prints by default and
 * also write a result per test, as vitest and the Playwright suites do:
 * node.xml in SP_JUNIT_DIR, else in test-results/<run id>/ of the folder they
 * run from. A reporter given on the command line replaces both.
 */
function nodeTestArgs(args, env = process.env, cwd = process.cwd(), now = new Date()) {
  if (args.some(arg => arg.startsWith('--test-reporter'))) return args
  // Node's own default: spec on a terminal, and everywhere from Node 23; tap before.
  const shown = process.stdout.isTTY || Number(process.versions.node.split('.')[0]) >= 23 ? 'spec' : 'tap'
  const folder = env.SP_JUNIT_DIR ? path.resolve(env.SP_JUNIT_DIR) : runFolder(path.join(cwd, 'test-results'), env, now)
  fs.mkdirSync(folder, { recursive: true })
  return [
    `--test-reporter=${shown}`, '--test-reporter-destination=stdout',
    '--test-reporter=junit', `--test-reporter-destination=${path.join(folder, 'node.xml')}`,
    ...args,
  ]
}

module.exports = { guard, nodeTestArgs }
if (require.main === module) {
  const [kind, ...args] = process.argv.slice(2)
  guard(kind, args)
  if (kind === 'desktop') {
    const result = require('node:child_process').spawnSync(process.execPath, ['--test', ...nodeTestArgs(args)], { stdio: 'inherit' })
    process.exit(result.status ?? 1)
  }
}
