// The window's unit tests write a result per test (JUnit) beside what Node
// prints (scripts/test-hub-guard.cjs nodeTestArgs), as vitest and the
// Playwright suites do.
const assert = require('node:assert/strict')
const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const GUARD = path.join(__dirname, '..', 'scripts', 'test-hub-guard.cjs')

function run(env, extra = []) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-node-junit-'))
  const spec = path.join(dir, 'one.test.js')
  fs.writeFileSync(spec, "require('node:test')('one passes', () => {})\n")
  // VERIFY_HUB_SLOT: the guard's own check of a local run is not what is
  // tested here. NODE_TEST_CONTEXT would make the inner run report to this
  // one instead of through its reporters.
  const childEnv = { ...process.env, VERIFY_HUB_SLOT: '1', SP_E2E_RUN_ID: '', ...env }
  delete childEnv.NODE_TEST_CONTEXT
  const result = spawnSync(process.execPath, [GUARD, 'desktop', ...extra, spec], { cwd: dir, encoding: 'utf8', env: childEnv })
  return { dir, result }
}

test('node.xml goes to SP_JUNIT_DIR, and what is printed is Node\'s default', (t) => {
  const junit = fs.mkdtempSync(path.join(os.tmpdir(), 'sp-node-junit-dir-'))
  const { dir, result } = run({ SP_JUNIT_DIR: junit })
  t.after(() => [dir, junit].forEach(d => fs.rmSync(d, { recursive: true, force: true })))
  assert.equal(result.status, 0, result.stderr)
  assert.match(fs.readFileSync(path.join(junit, 'node.xml'), 'utf8'), /<testcase name="one passes"/)
  // Off a terminal: spec from Node 23, tap before.
  const major = Number(process.versions.node.split('.')[0])
  assert.match(result.stdout, major >= 23 ? /✔ one passes/ : /^TAP version 13$/m)
  assert.doesNotMatch(result.stdout, /<testsuites/)
  assert.ok(!fs.existsSync(path.join(dir, 'test-results')))
})

test('without SP_JUNIT_DIR, node.xml goes to test-results/<run id>/ where the tests run', (t) => {
  const { dir, result } = run({ SP_JUNIT_DIR: '' })
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  assert.equal(result.status, 0, result.stderr)
  const runs = fs.readdirSync(path.join(dir, 'test-results'))
  assert.equal(runs.length, 1)
  assert.match(runs[0], /^\d{8}-\d{6}-\d+$/)
  assert.match(fs.readFileSync(path.join(dir, 'test-results', runs[0], 'node.xml'), 'utf8'), /one passes/)
})

test('a reporter on the command line replaces both', (t) => {
  const { dir, result } = run({ SP_JUNIT_DIR: '' }, ['--test-reporter=tap'])
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  assert.equal(result.status, 0, result.stderr)
  assert.match(result.stdout, /^TAP version 13$/m)
  assert.ok(!fs.existsSync(path.join(dir, 'test-results')))
})
