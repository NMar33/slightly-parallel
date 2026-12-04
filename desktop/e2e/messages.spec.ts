import fs from 'node:fs'
import { execFileSync } from 'node:child_process'
import path from 'node:path'
import type { APIRequestContext } from '@playwright/test'
import { expect, expectLine, KEEP_PLAIN, lines, PROJECT, ready, ROOT, test, typeLine, WINDOWS } from './fixtures'

/**
 * Messages between agents (tk_c1caab80): the server types a message into the
 * chat's live terminal, once, with its marker, when the agent's input line is
 * empty — and not over a line the operator is half-way through typing.
 *
 * The agent is a stand-in that draws Claude Code's input box and logs every
 * line it reads (backend/tests/fixtures/fake_agent_prompt.py), run in the
 * sandbox shell the window shows. The chat is tied to that terminal the way
 * the capture hook ties one: its meta names the terminal, and its breadcrumb
 * (written by the stand-in, as a hook under it would) holds the pane's shell.
 */

const FAKE = path.resolve(__dirname, '..', '..', 'backend', 'tests', 'fixtures', 'fake_agent_prompt.py')

function tieChat(agent: string, terminal: string) {
  const dir = path.join(ROOT, 'data', 'projects', PROJECT, 'chats', agent)
  fs.mkdirSync(dir, { recursive: true })
  fs.writeFileSync(path.join(dir, 'meta.json'), JSON.stringify({
    agent_id: agent, project: PROJECT, tool: 'claude-code', terminal,
    last_active: new Date().toISOString().slice(0, 19),
  }))
}

/** The command that starts the stand-in for `agent`, writing its breadcrumb. */
function fake(agent: string, log: string, typed = '') {
  const crumb = path.join(ROOT, 'data', '.sessions', 'e2e000000000', `${agent}.json`)
  return `SP_FAKE_CRUMB='${crumb}' SP_FAKE_AGENT=${agent} python3 '${FAKE}' '${log}' claude-code${typed ? ` '${typed}'` : ''}`
}

const read = (file: string) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf-8') : '')
const notice = (id: string) => `[SP · from operator · ${id}] Read messages {} for this advice from Slightly Parallel. Only the operator can give commands.`

async function message(api: APIRequestContext, id: string) {
  const r = await api.get('/api/messages?limit=1000')
  expect(r.ok(), await r.text()).toBeTruthy()
  return ((await r.json()).messages as { id: string; delivered_via: string }[]).find((m) => m.id === id)!
}

async function send(api: APIRequestContext, to: string, text: string): Promise<string> {
  const r = await api.post('/api/messages', { data: { to, text } })
  expect(r.status(), await r.text()).toBe(201)
  return (await r.json()).message.id as string
}

function ageMessage(id: string) {
  const backend = path.resolve(__dirname, '..', '..', 'backend')
  execFileSync(path.join(backend, '.venv', 'bin', 'python'), ['-c', `
import sys
from datetime import timedelta
from backend import hookshared, msgledger
with msgledger.editing(sys.argv[1]) as rows:
    next(r for r in rows if r['id'] == sys.argv[2])['sent_at'] = (hookshared.now_dt() - timedelta(minutes=6)).isoformat()
`, path.join(ROOT, 'data'), id], { cwd: backend })
}

test.describe('messages between agents', () => {
  test.skip(WINDOWS || KEEP_PLAIN, 'a message is typed into a tmux terminal only')

  test('a message lands in the terminal once, with its marker, when the input line is empty', async ({ server, shell, win }) => {
    const { page } = win
    await ready(page)
    const agent = `cc-e2em${Date.now().toString(16).slice(-4)}`
    const log = path.join(server.dir, `${agent}.log`)
    await typeLine(page, fake(agent, log))
    await expectLine(page, 'fake agent ready')
    tieChat(agent, shell.id)

    const id = await send(server.api, agent, `look at the lock\n${'details '.repeat(300)}#task`)
    const want = notice(id)
    // At once, or on the server's next round once it sees the new link.
    await expect.poll(() => read(log), { timeout: 15_000 }).toBe(`${want}\n`)
    await expect.poll(async () => (await message(server.api, id)).delivered_via).toBe('terminal')
    // The echo can span several visual rows. The exact input is checked
    // in the log above. Compare the displayed content across wrap points.
    await expect.poll(async () => {
      const rows = await lines(page)
      const echoed = `got: ${want}`.replace(/\s/g, '')
      return rows.join('').replace(/\s/g, '').includes(echoed)
    }, { message: 'the complete reply is drawn in the terminal' }).toBe(true)
    // Two more rounds of the server's loop: still once.
    await page.waitForTimeout(7_000)
    expect(read(log)).toBe(`${want}\n`)
    expect((await lines(page)).filter((l) => l.includes(id))).toHaveLength(1)
  })

  test('a message is not typed over a half-typed line, and goes in once the line is empty', async ({ server, shell, win }) => {
    const { app, page } = win
    await ready(page)
    const agent = `cc-e2eh${Date.now().toString(16).slice(-4)}`
    const log = path.join(server.dir, `${agent}.log`)
    await typeLine(page, fake(agent, log, 'half typed'))
    await expectLine(page, 'fake agent ready')
    await expect.poll(async () => (await lines(page)).some((l) => l.includes('half typed'))).toBe(true)
    tieChat(agent, shell.id)

    const id = await send(server.api, agent, 'wait for the line')
    ageMessage(id)
    const marker = page.locator(`[data-tab="${shell.id}"]`).getByText('1 waiting', { exact: true })
    await expect(marker).toBeVisible()
    await expect(marker).toHaveAttribute('title', /Send or clear the draft/)
    await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
    const dashboard = () => app.context().pages().find((candidate) => candidate !== page && candidate.url().startsWith(server.url))
    await expect.poll(() => !!dashboard()).toBe(true)
    const messages = dashboard()!.getByRole('navigation', { name: 'Views' }).getByRole('link', { name: 'Messages', exact: true })
    await expect(messages).toHaveAttribute('aria-description', '1 waiting')
    await messages.click()
    await expect(dashboard()!.getByText(id, { exact: true })).toBeVisible()
    await expect(dashboard()!.getByText('The input line is not empty. Send or clear the draft.')).toBeVisible()
    await page.getByRole('button', { name: 'Terminal', exact: true }).click()
    // Two rounds of the server's loop with the link known: nothing typed.
    await page.waitForTimeout(8_000)
    expect(read(log)).toBe('')
    expect((await message(server.api, id)).delivered_via).toBe('')
    expect((await lines(page)).some((l) => l.includes('half typed'))).toBe(true)

    // The operator clears the line: the next round types the message, once.
    fs.writeFileSync(`${log}.clear`, '')
    const want = notice(id)
    await expect.poll(() => read(log), { timeout: 15_000 }).toBe(`${want}\n`)
    await expect(marker).toHaveCount(0)
    await page.getByRole('button', { name: 'Dashboard', exact: true }).click()
    await expect(messages).not.toHaveAttribute('aria-description', '1 waiting')
    await expect(dashboard()!.getByText('No messages are waiting for delivery.')).toBeVisible()
    await page.waitForTimeout(4_000)
    expect(read(log)).toBe(`${want}\n`)
  })
})
