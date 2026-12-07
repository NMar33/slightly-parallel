import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import type { ReporterDescription } from '@playwright/test'

/**
 * What lets two test runs share one machine and one checkout: a port of the
 * run's own, a folder of the run's own and a per-test report. Shared by
 * frontend/playwright.config.ts, desktop/e2e/playwright.config.ts and
 * vite.config.ts (vitest).
 *
 * A Playwright config is loaded by the runner and again by every worker, so
 * whatever the runner picks is written into its environment: the workers
 * inherit it and read the same number and folder. No import.meta here: the
 * desktop config loads this file as CommonJS (see buildDist.ts).
 */

const PICK = "const s=require('node:net').createServer();s.listen(0,'127.0.0.1',()=>{process.stdout.write(String(s.address().port));s.close()})"

/** A loopback port nobody listens on now: bound to 0, read, released. A
 *  child node does it, so a config (CommonJS, no await) gets it at once. */
export function freePort(): number {
  return Number(execFileSync(process.execPath, ['-e', PICK], { encoding: 'utf8' }))
}

/** The port named in `env[name]` when given, else a free one, written back
 *  so the server, the workers and the specs see the same number. */
export function portFrom(name: string, env: NodeJS.ProcessEnv = process.env): number {
  const given = Number(env[name])
  const port = Number.isInteger(given) && given > 0 ? given : freePort()
  env[name] = String(port)
  return port
}

/** A run folder's name: the run's local start time and the runner's pid. */
const RUN = /^\d{8}-\d{6}-\d+$/
/** Run folders older than this go when a new run starts. */
const KEEP_MS = 24 * 3600_000

function stamp(d: Date): string {
  const two = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}${two(d.getMonth() + 1)}${two(d.getDate())}-${two(d.getHours())}${two(d.getMinutes())}${two(d.getSeconds())}`
}

/**
 * The folder this run writes into: base/<run id>. Playwright empties its
 * output folder when a run starts, so a second run in the same checkout
 * erased the first one's traces. The runner makes the id (SP_E2E_RUN_ID,
 * unless given) and removes the run folders in base older than a day; its
 * workers inherit the id.
 */
export function runFolder(base: string, env: NodeJS.ProcessEnv = process.env): string {
  if (!env.SP_E2E_RUN_ID) {
    env.SP_E2E_RUN_ID = `${stamp(new Date())}-${process.pid}`
    pruneRuns(base)
  }
  return path.join(base, env.SP_E2E_RUN_ID)
}

/** Remove the run folders in base not touched for a day; nothing else there. */
export function pruneRuns(base: string, now = Date.now()): void {
  let names: string[] = []
  try { names = fs.readdirSync(base) } catch { return }
  for (const name of names) {
    if (!RUN.test(name)) continue
    const dir = path.join(base, name)
    try {
      if (now - fs.statSync(dir).mtimeMs > KEEP_MS) fs.rmSync(dir, { recursive: true, force: true })
    } catch { /* another run removed it */ }
  }
}

/** A Playwright suite's output folder for this run (runFolder). The list of
 *  the last run's failures stays in base, so --last-failed still finds it. */
export function playwrightOutput(base: string, env: NodeJS.ProcessEnv = process.env): string {
  env.PLAYWRIGHT_LAST_RUN_OUTPUT_FILE ??= path.join(base, '.last-run.json')
  return runFolder(base, env)
}

/** Playwright's own --output, when the command line gives one: it replaces
 *  the config's outputDir, and the run's report goes beside its traces. */
export function cliOutput(argv: string[] = process.argv, cwd = process.cwd()): string | undefined {
  for (let i = 0; i < argv.length; i++) {
    const [flag, inline] = argv[i].split('=', 2)
    if (flag !== '--output') continue
    const value = inline ?? argv[i + 1]
    return value ? path.resolve(cwd, value) : undefined
  }
  return undefined
}

/**
 * Where a runner writes its per-test report (JUnit XML): SP_JUNIT_DIR/<kind>.xml
 * when the caller names a folder, else <kind>.xml in the run's own folder.
 * The kinds: vitest, playwright (the browser suite), electron (the window).
 */
export function junitFile(kind: string, own: string, env: NodeJS.ProcessEnv = process.env): string {
  return path.join(env.SP_JUNIT_DIR ? path.resolve(env.SP_JUNIT_DIR) : own, `${kind}.xml`)
}

/** A Playwright suite's JUnit reporter: <kind>.xml in the run's folder (the
 *  --output folder, or SP_JUNIT_DIR), a test that passed only on a retry
 *  recorded as flaky with its failed attempts. None for --list: nothing ran. */
export function junitReporter(kind: string, own: string, argv: string[] = process.argv, env: NodeJS.ProcessEnv = process.env): ReporterDescription[] {
  if (argv.includes('--list')) return []
  return [['junit', { outputFile: junitFile(kind, cliOutput(argv) ?? own, env), includeRetries: true }]]
}
