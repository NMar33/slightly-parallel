// @vitest-environment node
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { cliOutput, freePort, junitFile, junitReporter, playwrightOutput, portFrom, runFolder } from '../../tests/e2e/testRun'

/** Whether a server can listen on the port now. */
function listens(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const s = net.createServer().once('error', () => resolve(false))
    s.listen(port, '127.0.0.1', () => s.close(() => resolve(true)))
  })
}

describe('two end-to-end runs on one machine', () => {
  it('a run without a named port gets one nobody listens on', async () => {
    const port = freePort()
    expect(port).toBeGreaterThan(0)
    expect(await listens(port)).toBe(true)
  })

  it('the picked port is written back, so the workers and the server read the same one', () => {
    const env: NodeJS.ProcessEnv = {}
    const port = portFrom('SP_E2E_PORT', env)
    expect(env.SP_E2E_PORT).toBe(String(port))
    // A worker loads the config again with the runner's environment.
    expect(portFrom('SP_E2E_PORT', env)).toBe(port)
  })

  it('a named port still wins', () => {
    const env: NodeJS.ProcessEnv = { SP_DESKTOP_E2E_PORT: '8131' }
    expect(portFrom('SP_DESKTOP_E2E_PORT', env)).toBe(8131)
  })

  it('a port another server holds is never the one picked', async () => {
    const held = net.createServer()
    await new Promise<void>((resolve) => held.listen(0, '127.0.0.1', resolve))
    const port = (held.address() as net.AddressInfo).port
    try {
      for (let i = 0; i < 5; i++) expect(freePort()).not.toBe(port)
    } finally {
      await new Promise((resolve) => held.close(resolve))
    }
  })
})

describe('a folder per run', () => {
  let base = ''
  beforeEach(() => { base = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-runs-')) })
  afterEach(() => fs.rmSync(base, { recursive: true, force: true }))

  function made(name: string, daysAgo: number): string {
    const p = path.join(base, name)
    fs.mkdirSync(p, { recursive: true })
    const at = new Date(Date.now() - daysAgo * 24 * 3600_000)
    fs.utimesSync(p, at, at)
    return p
  }

  it('two runs in one checkout get two folders; a worker gets its runner\'s', () => {
    const a: NodeJS.ProcessEnv = {}
    const first = runFolder(base, a)
    expect(path.dirname(first)).toBe(base)
    expect(runFolder(base, { ...a })).toBe(first)
    expect(runFolder(base, { SP_E2E_RUN_ID: 'other' })).not.toBe(first)
  })

  it('a new run removes run folders older than a day and nothing else', () => {
    const old = made('20000101-000000-1', 3)
    const recent = made('20991231-235959-2', 0)
    const named = made('x11', 3)
    fs.writeFileSync(path.join(base, '.last-run.json'), '{}')
    runFolder(base, {})
    expect(fs.existsSync(old)).toBe(false)
    expect(fs.existsSync(recent) && fs.existsSync(named)).toBe(true)
    expect(fs.existsSync(path.join(base, '.last-run.json'))).toBe(true)
  })

  it('a worker, or a run given its id, removes nothing', () => {
    const old = made('20000101-000000-1', 3)
    runFolder(base, { SP_E2E_RUN_ID: '20991231-235959-2' })
    expect(fs.existsSync(old)).toBe(true)
  })

  it('--last-failed reads the last run\'s list beside the run folders', () => {
    const env: NodeJS.ProcessEnv = {}
    playwrightOutput(base, env)
    expect(env.PLAYWRIGHT_LAST_RUN_OUTPUT_FILE).toBe(path.join(base, '.last-run.json'))
  })
})

describe('a result per test from every runner', () => {
  const own = path.resolve('/r/test-results/20261207-120000-7')

  it('goes into the run\'s own folder, named by the runner', () => {
    expect(junitFile('electron', own, {})).toBe(path.join(own, 'electron.xml'))
  })

  it('goes where SP_JUNIT_DIR says, when the caller names a folder', () => {
    expect(junitFile('vitest', own, { SP_JUNIT_DIR: '/hub/job-12' })).toBe(path.resolve('/hub/job-12', 'vitest.xml'))
    expect(junitFile('vitest', own, { SP_JUNIT_DIR: 'rel' })).toBe(path.resolve('rel', 'vitest.xml'))
  })

  it('follows --output, where CI keeps each Linux mode apart', () => {
    const desktop = path.resolve('/r/desktop')
    expect(cliOutput(['node', 'cli.js', 'test', '--output=e2e/test-results/x11'], desktop)).toBe(path.resolve(desktop, 'e2e/test-results/x11'))
    expect(cliOutput(['node', 'cli.js', 'test', '--output', 'out'], desktop)).toBe(path.resolve(desktop, 'out'))
    expect(cliOutput(['node', 'cli.js', 'test', 'a.spec.ts'], desktop)).toBeUndefined()
  })

  it('a Playwright run records flaky tests; --list, which runs nothing, writes no report', () => {
    expect(junitReporter('playwright', own, ['node', 'cli.js', 'test'], {})).toEqual(
      [['junit', { outputFile: path.join(own, 'playwright.xml'), includeRetries: true }]])
    expect(junitReporter('playwright', own, ['node', 'cli.js', 'test', '--list'], {})).toEqual([])
  })
})
