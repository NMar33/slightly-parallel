// Shared by npm scripts and by the underlying tools' config entry points.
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
module.exports = { guard }
if (require.main === module) {
  const [kind, ...args] = process.argv.slice(2)
  guard(kind, args)
  if (kind === 'desktop') {
    const result = require('node:child_process').spawnSync(process.execPath, ['--test', ...args], { stdio: 'inherit' })
    process.exit(result.status ?? 1)
  }
}
