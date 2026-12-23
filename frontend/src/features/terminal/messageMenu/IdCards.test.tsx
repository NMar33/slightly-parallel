import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ILinkProvider, Terminal } from 'xterm'

import type { ScreenApi } from '../Screen'
import { flushPrefs } from '../../../lib/uiPrefs'
import { AgentDrillById } from '../../project/AgentDrill'
import { resetKept } from './data'
import { MessageLayer, type LayerSlot } from './MessageMenu'

/*
 * The record cards over the terminal: a row of the terminal
 * names a record, its link opens the card, the card reads the record by
 * its page's route and acts by the operator's.
 */

const SHA = '47feacd0f0e1d2c3b4a5968778695a4b3c2d1e0f'

let posts: Array<[string, Record<string, unknown>]>
let gets: string[]
let opened: string[]
let clip: string[]
let terminals: Array<Record<string, unknown>>
let visionArchived: string | undefined
/** Every request that is not a read: method and path. */
let nonGets: Array<[string, string]>

function answer(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }))
}

const DECISION = {
  metadata: { id: 'dc_0badc0de', decision_text: 'x', weight: 'major', created_date: '2611-18', created_time: '10:42:00', project: 'harbor', agent_id: 'cc-e0001005' },
  text: { decision: 'Hashes are checked before they underline', why: 'A hex word is not a commit.', alternatives: ['Underline every hex run — rejected: false links'] },
}
const CARD = { id: 'pu_1a2b3c4d', project: 'harbor', at: '2026-11-18T10:00:00', message: '', text: 'Records open in place in the terminal', context: 'Why it matters: fewer windows',
  tasks: [{ id: 'tk_1' }], notes: [], cores: [], commits: [{ sha: 'a' }], images: [{ url: 'x' }], links: [], files: [], placements: [] }
const CORE = { id: 'cr_00ff00aa', project: 'harbor', name: 'Terminal window', type: 'interface', reason: 'Where the operator works', status: 'view',
  notes: [{ id: 'cn_1', at: '2026-11-17T10:00:00', author: 'operator', text: 'Menus came first', comment: '' }],
  tasks: [{ id: 'tk_e0001008', title: 'Message menu', status: 'done', archived_at: '' }] }
const SKILL = { metadata: { id: 'sk_abcdef01', name: 'write-a-note', description: 'Write a note for the operator', status: 'active' },
  skill: { current: { n: 2, skill_md: '---\nname: write-a-note\ndescription: Write a note for the operator\n---\n# Steps\n\nWrite **the note** first.' }, installs: [{ project: 'other', status: 'fresh' }] } }
const AGENT = { agent: { agent_id: 'cc-e0001005', agent_name: 'messages', tool: 'claude-code', session_ref: 'abc-123', project: 'harbor', last_active: '2026-11-18T10:00:00', message_count: 12 } }
const TOPIC = { id: 'ep_12345678', project: 'harbor', name: 'Sandbox', title: 'How do I run the sandbox?', what: 'The sandbox server.', state: 'active',
  stops: [{ id: 's1', at: '2026-11-18T09:00:00', author: 'cc-1', text: 'Started it on 8133', task_id: '', turn: 1 }],
  shots: [{ id: 'sh1', src: '/api/entrypoints/shots/sh1/file', caption: 'Home' }], open_tasks: 1 }
const COMMIT = { sha: SHA, short: SHA.slice(0, 7), project: 'harbor', subject: 'Records open in place', author: 'nick', at: '2026-11-18T10:00:00',
  files: [{ path: 'frontend/a.ts', add: 10, del: 2 }], files_n: 1, add: 10, del: 2, tasks: ['tk_e0001004'], agent: 'cc-e0001005' }

/* A message as GET /api/messages/{id} gives it (every field of the ledger row), one per state. */
const MSG = {
  project: 'harbor', from_agent: 'cc-e0001005', to_agent: 'codex-9f3e21b0', text: '', sent_at: '2026-11-18T10:00:00', reply_to: '',
  delivered_at: '', delivered_via: '', landed_at: '', landed_turn: '', read_at: '', strayed: '', codex_thread: '', codex_checked: '',
  terminal_sid: '', terminal_state: '', wait_reason: '', wait_reported_at: '', wait_reminded_at: '',
}
const READ = { ...MSG, id: 'msg_aaaa1111', text: 'A message the agent has read', delivered_at: '2026-11-18T10:01:00', delivered_via: 'terminal',
  landed_at: '2026-11-18T10:01:00', landed_turn: '4', read_at: '2026-11-18T10:05:00' }
const READ_REPLY = { ...MSG, id: 'msg_aaaa2222', from_agent: 'codex-9f3e21b0', to_agent: 'cc-e0001005', text: 'Its reply', reply_to: 'msg_aaaa1111' }
const QUEUED = { ...MSG, id: 'msg_bbbb1111', text: 'A message still waiting for its turn', wait_reason: 'busy', wait_reported_at: '2026-11-18T10:02:00' }
const URGENT = { ...QUEUED, id: 'msg_eeee1111', delivery: 'hard' }
const ORDINARY = { ...QUEUED, id: 'msg_ffff1111', delivery: 'normal' }
const LONE = { ...MSG, id: 'msg_cccc1111', text: 'A message nobody answered', delivered_at: '2026-11-18T10:01:00', delivered_via: 'terminal' }
/* A program's answer (backend/programs.py): its sender is labelled as a program. */
const FROM_PROGRAM = { ...MSG, id: 'msg_dddd1111', from_agent: 'prog-test-hub', to_agent: 'cc-e0001005', text: 'Suite queued as job 4',
  reply_to: 'msg_aaaa1111', delivered_at: '2026-11-18T10:01:00', delivered_via: 'terminal' }
const MESSAGES: Record<string, { message: typeof MSG & { id: string }; thread: Array<typeof MSG & { id: string }> }> = {
  '/api/messages/msg_aaaa1111': { message: READ, thread: [READ, READ_REPLY] },
  '/api/messages/msg_bbbb1111': { message: QUEUED, thread: [QUEUED] },
  '/api/messages/msg_eeee1111': { message: URGENT, thread: [URGENT] },
  '/api/messages/msg_ffff1111': { message: ORDINARY, thread: [ORDINARY] },
  '/api/messages/msg_cccc1111': { message: LONE, thread: [LONE] },
  '/api/messages/msg_dddd1111': { message: FROM_PROGRAM, thread: [FROM_PROGRAM] },
}

beforeEach(() => {
  posts = []; gets = []; opened = []; clip = []; terminals = []; nonGets = []
  visionArchived = undefined
  localStorage.clear()
  resetKept()
  Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (s: string) => { clip.push(s) } }, configurable: true })
  vi.spyOn(window, 'open').mockImplementation((u?: string | URL) => { opened.push(String(u)); return null })
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = String(url)
    const method = (init?.method ?? 'GET').toUpperCase()
    if (method !== 'GET' && method !== 'HEAD') nonGets.push([method, path])
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body ?? '{}')) as Record<string, unknown>
      posts.push([path, body])
      if (path === '/api/visions/vs_0123abcd/update') visionArchived = String(body.archived_at)
      if (path === '/api/undo/restore' && body.id === 'vs_0123abcd') visionArchived = undefined
      if (path === '/api/terminal/sessions') return answer({ session: { id: 't-new', label: 'x', project: 'harbor' } })
      return answer({ ok: true })
    }
    gets.push(path)
    if (MESSAGES[path]) return answer(MESSAGES[path])
    if (path === '/api/decisions/dc_0badc0de') return answer(DECISION)
    if (path === '/api/rules/rl_a9306fb1') return answer({ metadata: { id: 'rl_a9306fb1', l1: 'Keep replies in the inbox', status: 'active' }, l2: 'The rule body' })
    if (path === '/api/problems/pb_deadbeef') return answer({ metadata: { id: 'pb_deadbeef', l1: 'Prompt lost', status: 'open' }, l2: 'The problem body' })
    if (path === '/api/visions/vs_0123abcd') return answer({ metadata: { id: 'vs_0123abcd', l1: 'A shared terminal', archived_at: visionArchived }, l2: 'The vision body' })
    if (path === '/api/messages/msg_12345678') {
      const message = { id: 'msg_12345678', from_agent: 'cc-e0001005', to_agent: 'codex-9f3e21b0', text: 'The actual message body', delivered_via: 'terminal', read_at: '' }
      return answer({ message, thread: [message, { ...message, id: 'msg_abcdef01', text: 'The reply' }] })
    }
    if (path === '/api/publishing/cards/pu_1a2b3c4d') return answer(CARD)
    if (path === '/api/cores/cr_00ff00aa') return answer(CORE)
    if (path === '/api/skills/sk_abcdef01') return answer(SKILL)
    if (path === '/api/agent/cc-e0001005') return answer(AGENT)
    if (path.startsWith('/api/tasks/mentions/by-agent')) return answer({ agents: { 'cc-e0001005': [{ task_id: 'tk_e0001004', title: 'Clickable ids', at: '2026-11-18T10:00' }] } })
    if (path === '/api/terminal/sessions') return answer({ sessions: terminals })
    if (path === '/api/terminal/tabs') return answer({ tabs: {} })
    if (path === '/api/terminal/state') return answer({ enabled: true })
    if (path === '/api/terminal/branch/cc-e0001005') return answer({ command: 'cd /w && claude -r abc-123 --fork-session', project: 'harbor', cwd: '/w', name: 'messages' })
    if (path.startsWith('/api/entrypoints/desk')) return answer({ topics: [TOPIC], projects: ['harbor'] })
    if (path.startsWith('/api/git/commit?repo=harbor&sha=47feacd0')) return answer(path.includes('diff=1') ? { ...COMMIT, diff: 'diff --git a/frontend/a.ts b/frontend/a.ts\n+added line\n-removed line', diff_cut: false } : COMMIT)
    if (path.startsWith('/api/tasks/tk_')) return answer({ metadata: { id: 'tk_e0001004', title: 'Clickable ids', status: 'doing', project: 'harbor' } })
    return answer({ detail: 'Not Found' }, 404)
  }))
})
afterEach(() => {
  // A preference a test queued (a core's link sets one) is sent now, to this
  // test's mock: no test sees a write left over from another.
  flushPrefs()
  vi.unstubAllGlobals(); vi.restoreAllMocks(); document.body.innerHTML = ''
})

/** Longer than any write's debounce (uiPrefs waits 400 ms). */
const PAST_EVERY_DEBOUNCE_MS = 1000

interface Rig { slot: LayerSlot; said: string[]; went: string[] }

function rig(project = 'harbor', agentId = ''): Rig {
  const r: Rig = { slot: null as unknown as LayerSlot, said: [], went: [] }
  const api: ScreenApi = { find: () => {}, range: () => {}, copyScreen: () => {}, copyLast: () => {}, rowsAt: async () => null, selection: () => '', ownMenu: () => {},
    editor: () => 'code', openPath: (p) => r.went.push(`path:${p.path}:${p.line}`) }
  function Fake({ slot }: { slot: LayerSlot }) {
    r.slot = slot
    slot.bind(api)
    return <div data-testid="screen" />
  }
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MessageLayer agentId={agentId} project={project} say={(s) => r.said.push(s)} refocus={() => {}} goTo={(sid) => r.went.push(sid)}>
        {(slot) => <Fake slot={slot} />}
      </MessageLayer>
    </QueryClientProvider>,
  )
  return r
}

type Link = { text: string; activate: (e: MouseEvent) => void }

/** One row of a terminal, the layer's link provider on it: the links it gives. */
async function linksOf(r: Rig, text: string): Promise<Link[]> {
  let provider: ILinkProvider | null = null
  const cells = [...text]
  const line = { length: cells.length, getCell: (x: number) => ({ getWidth: () => 1, getChars: () => cells[x] ?? '' }) }
  const term = {
    buffer: { active: { viewportY: 0, getLine: () => line } },
    registerLinkProvider: (p: ILinkProvider) => { provider = p; return { dispose: () => {} } },
    element: document.createElement('div'), rows: 1, cols: cells.length,
  } as unknown as Terminal
  document.body.appendChild(term.element!)
  act(() => r.slot.hooks.terminal?.(term, 'live'))
  return new Promise((res) => provider!.provideLinks(1, (l) => res((l ?? []) as never)))
}

async function open(r: Rig, row: string, id: string): Promise<HTMLElement> {
  const links = await linksOf(r, row)
  const link = links.find((l) => l.text === id)
  expect(link, `${id} is a link in «${row}»`).toBeTruthy()
  act(() => link!.activate(new MouseEvent('mouseup', { clientX: 50, clientY: 5 })))
  return screen.findByRole('dialog')
}

// The record's own writes: the preferences a link sets (persistPref) are not the record's.
const writes = () => posts.filter(([p]) => p !== '/api/prefs')

const button = (card: HTMLElement, name: string | RegExp) => within(card).getByRole('button', { name })

/* The card's status chip, the one chip of a message card. */
const chips = (card: HTMLElement) => [...card.querySelectorAll('.aq-chip')].map((c) => c.textContent)
const buttons = (card: HTMLElement) => within(card).getAllByRole('button').map((b) => b.textContent || b.getAttribute('aria-label'))

describe('the record cards', () => {
  it('leaves ids inside printed addresses to the address handler', async () => {
    const r = rig()
    const row = 'https://example.test/rules#rl_a9306fb1 /api/messages/msg_12345678 vs_0123abcd'
    const links = await linksOf(r, row)
    expect(links.map((link) => link.text)).toEqual(['vs_0123abcd'])
  })

  it('opens a rule, its page, and archives it through the Rules route', async () => {
    const r = rig()
    const card = await open(r, 'Rule rl_a9306fb1', 'rl_a9306fb1')
    await within(card).findByText('Keep replies in the inbox')
    fireEvent.click(button(card, 'Archive'))
    await waitFor(() => expect(writes()).toContainEqual(['/api/rules/rl_a9306fb1/update', { actor: 'operator', status: 'archived' }]))
    const again = screen.queryByRole('dialog') ?? await open(r, 'Rule rl_a9306fb1', 'rl_a9306fb1')
    fireEvent.click(await within(again).findByRole('button', { name: 'Open on the Rules page' }))
    expect(opened.at(-1)).toBe(`${window.location.origin}/rules#rl_a9306fb1`)
  })

  it('shows the message, sender and status, and opens its replies in the card', async () => {
    const r = rig()
    const card = await open(r, '[SP · from cc-e0001005 · msg_12345678] Read messages', 'msg_12345678')
    await within(card).findByText('The actual message body')
    expect(within(card).getByText('cc-e0001005')).toBeTruthy()
    expect(within(card).getByText('Delivered')).toBeTruthy()
    fireEvent.click(button(card, 'Open thread'))
    expect(await within(card).findByText('The reply')).toBeTruthy()
    expect(writes()).toEqual([])
  })

  it('archives a vision and resolves a problem through their page routes', async () => {
    const r = rig()
    const vision = await open(r, 'Vision vs_0123abcd', 'vs_0123abcd')
    await within(vision).findByText('A shared terminal')
    fireEvent.click(button(vision, 'Archive'))
    expect(writes()).toEqual([])
    fireEvent.click(button(vision, 'Cancel'))
    expect(writes()).toEqual([])
    fireEvent.click(button(vision, 'Archive'))
    fireEvent.click(button(vision, 'Confirm archive'))
    await waitFor(() => expect(writes()).toContainEqual([
      '/api/visions/vs_0123abcd/update', { actor: 'operator', archived_at: expect.stringMatching(/^\d{4}-\d{2}$/) },
    ]))
    const restore = await within(vision).findByRole('button', { name: 'Restore' })
    expect(button(vision, 'Open on the Visions page')).toBeDisabled()
    await waitFor(() => expect(restore).toBeEnabled())
    fireEvent.click(restore)
    await waitFor(() => expect(writes()).toContainEqual(['/api/undo/restore', { id: 'vs_0123abcd', actor: 'operator' }]))
    await waitFor(() => expect(button(vision, 'Open on the Visions page')).toBeEnabled())
    fireEvent.keyDown(window, { key: 'Escape' })

    const problem = await open(r, 'Problem pb_deadbeef', 'pb_deadbeef')
    await within(problem).findByText('Prompt lost')
    fireEvent.click(button(problem, 'Mark solved'))
    await waitFor(() => expect(writes()).toContainEqual([
      '/api/problems/pb_deadbeef/update', { actor: 'operator', status: 'resolved', resolved_date: expect.stringMatching(/^\d{4}-\d{2}$/) },
    ]))
  })

  it('a decision: what was decided, why, the rejected option, weight and day; opens on the Decisions page', async () => {
    const r = rig()
    const card = await open(r, 'Решение dc_0badc0de записано', 'dc_0badc0de')
    expect(card).toHaveAccessibleName('Decision dc_0badc0de')
    await within(card).findByText('Hashes are checked before they underline')
    expect(within(card).getByText('A hex word is not a commit.')).toBeTruthy()
    expect(within(card).getByText('Underline every hex run')).toBeTruthy()
    expect(within(card).getByText('major')).toBeTruthy()
    expect(within(card).getByText(/18\.11\.2026 10:42/)).toBeTruthy()
    fireEvent.click(button(card, 'Open on the Decisions page'))
    expect(opened).toEqual([`${window.location.origin}/decisions#project=harbor&month=2026-11&day=2611-18`])
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(writes()).toEqual([])
  })

  it('a Publish card: the text, the context and how much is attached; Escape closes it', async () => {
    const r = rig()
    const card = await open(r, '#publish → pu_1a2b3c4d', 'pu_1a2b3c4d')
    await within(card).findByText('Records open in place in the terminal')
    expect(within(card).getByText('Why it matters: fewer windows')).toBeTruthy()
    expect(within(card).getByText(/3 attachments/)).toBeTruthy()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    act(() => { void 0 })
    const again = await open(r, '#publish → pu_1a2b3c4d', 'pu_1a2b3c4d')
    fireEvent.click(button(again, 'Open on the Publish page'))
    expect(opened.at(-1)).toBe(`${window.location.origin}/publish#project=harbor`)
  })

  it('a core: its notes and tasks; a note is added by the operator\'s route; it opens on Architecture › cores', async () => {
    const r = rig()
    const card = await open(r, 'ядро cr_00ff00aa', 'cr_00ff00aa')
    await within(card).findByText('Terminal window')
    expect(within(card).getByText('Menus came first')).toBeTruthy()
    expect(within(card).getByRole('button', { name: 'tk_e0001008' })).toBeTruthy()
    fireEvent.click(button(card, 'Add a note'))
    fireEvent.change(within(card).getByRole('textbox', { name: 'The note' }), { target: { value: 'Ids open cards now' } })
    fireEvent.click(button(card, 'Save'))
    await waitFor(() => expect(posts).toContainEqual(['/api/cores/cr_00ff00aa/notes', { actor: 'operator', text: 'Ids open cards now' }]))
    await waitFor(() => expect(r.said).toContain('Note added to Terminal window'))
    fireEvent.click(button(card, 'Open in Architecture › cores'))
    expect(opened.at(-1)).toBe(`${window.location.origin}/architecture#project=harbor&core=cr_00ff00aa`)
    expect(localStorage.getItem('sp-architecture-tab-mode')).toBe('cores')
  })

  it('a task id inside a card opens that task\'s menu', async () => {
    const r = rig()
    const card = await open(r, 'ядро cr_00ff00aa', 'cr_00ff00aa')
    fireEvent.click(await within(card).findByRole('button', { name: 'tk_e0001008' }))
    await waitFor(() => expect(screen.getByRole('dialog')).toHaveAccessibleName('Task tk_e0001008'))
  })

  it('a skill: SKILL.md rendered; installs into the terminal\'s project by the Skills page\'s route', async () => {
    const r = rig()
    const card = await open(r, 'скилл sk_abcdef01', 'sk_abcdef01')
    expect(card).toHaveAccessibleName('Skill sk_abcdef01')
    await within(card).findByRole('heading', { name: 'Steps' })
    expect(within(card).getByText('the note').tagName).toBe('STRONG')
    expect(within(card).getByText('Installed in: other')).toBeTruthy()
    fireEvent.click(button(card, 'Install in harbor'))
    await waitFor(() => expect(posts).toContainEqual(['/api/skills/sk_abcdef01/install', { project: 'harbor', actor: 'operator' }]))
    await waitFor(() => expect(r.said).toContain('write-a-note installed in harbor'))
  })

  it('an entry point: its question, where it stopped and its shots', async () => {
    const r = rig()
    const card = await open(r, 'точка ep_12345678', 'ep_12345678')
    await within(card).findByText('Sandbox')
    expect(within(card).getByText('How do I run the sandbox?')).toBeTruthy()
    expect(within(card).getByText('Started it on 8133')).toBeTruthy()
    expect(within(card).getByRole('img', { name: 'Home' })).toHaveAttribute('src', '/api/entrypoints/shots/sh1/file')
    fireEvent.click(button(card, 'Open on the Entry points page'))
    expect(opened.at(-1)).toBe(`${window.location.origin}/entrypoints?topic=ep_12345678`)
  })

  it('a chat with no terminal open: its tasks; Resume opens it as the left sidebar does', async () => {
    const r = rig()
    const card = await open(r, 'чат cc-e0001005 ждёт', 'cc-e0001005')
    await within(card).findByText('messages')
    expect(within(card).getByText('No terminal of this chat is open.')).toBeTruthy()
    await within(card).findByRole('button', { name: 'tk_e0001004' })
    expect(within(card).queryByRole('button', { name: 'Go to its tab' })).toBeNull()
    fireEvent.click(button(card, 'Resume'))
    await waitFor(() => expect(posts).toContainEqual(['/api/terminal/sessions', { kind: 'resume', agent: 'cc-e0001005', role: 'chat', actor: 'operator' }]))
    await waitFor(() => expect(r.went).toEqual(['t-new']))
  })

  it('a chat with its terminal open: its state, «Go to its tab»; a branch opens in a window of its own', async () => {
    terminals = [{ id: 't-7', agent_id: 'cc-e0001005', state: 'waiting', kind: 'resume', label: 'messages', project: 'harbor' }]
    const r = rig()
    const card = await open(r, 'чат cc-e0001005 ждёт', 'cc-e0001005')
    await within(card).findByText('your turn')
    expect(within(card).queryByRole('button', { name: 'Resume' })).toBeNull()
    fireEvent.click(button(card, 'Go to its tab'))
    expect(r.went).toEqual(['t-7'])
    const again = await open(r, 'чат cc-e0001005 ждёт', 'cc-e0001005')
    fireEvent.click(await within(again).findByRole('button', { name: 'Branch into a new window' }))
    await waitFor(() => expect(posts).toContainEqual(['/api/terminal/sessions', { kind: 'shell', project: 'harbor', label: 'messages ⑂', command: 'cd /w && claude -r abc-123 --fork-session', role: 'chat', actor: 'operator' }]))
    await waitFor(() => expect(opened.at(-1)).toMatch(/\/term\?detached=t-new$/))
    expect(gets).toContain('/api/terminal/branch/cc-e0001005')
  })

  it('a commit of the project: subject, files, its Task: line; «Show the changes» reads the diff; copy the hash', async () => {
    const r = rig()
    const card = await open(r, `[master ${SHA.slice(0, 8)}] Records open in place`, SHA.slice(0, 8))
    expect(card).toHaveAccessibleName(/^Commit /)
    await within(card).findByText('Records open in place')
    expect(within(card).getByTestId('commit-files').textContent).toContain('frontend/a.ts+10−2')
    expect(within(card).getByRole('button', { name: 'tk_e0001004' })).toBeTruthy()
    fireEvent.click(button(card, 'Show the changes'))
    const diff = await within(card).findByRole('region', { name: 'Changes' })
    await within(diff).findByText('+added line')
    expect(gets).toContain(`/api/git/commit?repo=harbor&sha=${SHA.slice(0, 8)}&diff=1`)
    fireEvent.click(button(card, 'Copy the hash'))
    await waitFor(() => expect(clip).toEqual([SHA]))
    expect(writes()).toEqual([])
  })

  it('a hash that is no commit of the project, and hex that is no hash, are never links; each hash is asked once', async () => {
    const r = rig()
    const row = `d3adbee1 ${SHA.slice(0, 8)} 676175ea-a3c6-4ae1-adcc-5abf2659566a v1.2.3 https://x.io/c/${SHA}`
    expect((await linksOf(r, row)).map((l) => l.text)).toEqual([SHA.slice(0, 8)])
    expect((await linksOf(r, row)).map((l) => l.text)).toEqual([SHA.slice(0, 8)])
    expect(gets.filter((g) => g.startsWith('/api/git/commit'))).toEqual([
      '/api/git/commit?repo=harbor&sha=d3adbee1', `/api/git/commit?repo=harbor&sha=${SHA.slice(0, 8)}`,
    ])
  })

  it('a terminal with no project underlines no hash and asks nothing', async () => {
    const r = rig('')
    expect((await linksOf(r, `x ${SHA.slice(0, 8)} dc_0badc0de`)).map((l) => l.text)).toEqual(['dc_0badc0de'])
    expect(gets.filter((g) => g.startsWith('/api/git/commit'))).toEqual([])
  })

  it('an id the server does not know says so', async () => {
    const r = rig()
    const card = await open(r, 'dc_ffffffff', 'dc_ffffffff')
    await within(card).findByText('No such decision')
  })
})

/* Each state of a message card, and what an open or hovered card writes: nothing, with time run past every debounce. */
describe('a message card, by its state', () => {
  // Time is the test's: every assertion of «no write» first runs the clock
  // past the longest debounce a write could wait behind (uiPrefs: 400 ms).
  beforeEach(() => { vi.useFakeTimers({ shouldAdvanceTime: true }) })
  afterEach(() => { vi.useRealTimers() })
  const quiet = async (why: string) => {
    await act(async () => { await vi.advanceTimersByTimeAsync(PAST_EVERY_DEBOUNCE_MS) })
    expect(nonGets, why).toEqual([])
  }

  it('read: «Read» even though it was delivered; the reply is in its thread; it only reads', async () => {
    const r = rig()
    const card = await open(r, '[SP · from cc-e0001005 · msg_aaaa1111] Read messages', 'msg_aaaa1111')
    expect(card).toHaveAccessibleName('Agent message msg_aaaa1111')
    await within(card).findByText('A message the agent has read')
    expect(chips(card)).toEqual(['Read'])
    expect(within(card).queryByText('Delivered')).toBeNull()
    expect(buttons(card)).toEqual(['Close', 'Open thread', 'Copy the id'])
    fireEvent.click(button(card, 'Open thread'))
    expect(await within(card).findByText('Its reply')).toBeTruthy()
    expect(within(card).queryByText('No replies')).toBeNull()
    expect(button(card, 'msg_aaaa2222')).toBeTruthy()
    expect(button(card, 'Hide thread')).toBeTruthy()
    await quiet('the card was only read')
  })

  it('a program\'s message names its sender as a program; agents are named as before', async () => {
    const r = rig()
    const card = await open(r, '[SP · from prog-test-hub (программа) · msg_dddd1111] Read messages', 'msg_dddd1111')
    await within(card).findByText('Suite queued as job 4')
    expect(within(card).getByText('prog-test-hub · program')).toBeTruthy()
    expect(within(card).getByText('cc-e0001005')).toBeTruthy()
    await quiet('the card was only read')
  })

  it.each([['msg_eeee1111', ['Queued', 'Urgent (Hard)']], ['msg_ffff1111', ['Queued']]])('names a delivery mode only when it is not the ordinary one: %s', async (id, shown) => {
    const card = await open(rig(), `[SP · from cc-e0001005 · ${id}] Read messages`, id)
    await within(card).findByText('A message still waiting for its turn')
    expect(chips(card)).toEqual(shown)
  })

  it('queued: not delivered yet, «Queued»; the same two actions', async () => {
    const r = rig()
    const card = await open(r, '[SP · from cc-e0001005 · msg_bbbb1111] Read messages', 'msg_bbbb1111')
    await within(card).findByText('A message still waiting for its turn')
    expect(chips(card)).toEqual(['Queued'])
    expect(within(card).queryByText('Delivered')).toBeNull()
    expect(within(card).queryByText('Read')).toBeNull()
    expect(buttons(card)).toEqual(['Close', 'Open thread', 'Copy the id'])
    expect(within(card).getByText('cc-e0001005')).toBeTruthy()
    expect(within(card).getByText('codex-9f3e21b0')).toBeTruthy()
    fireEvent.click(button(card, 'Copy the id'))
    await waitFor(() => expect(clip).toEqual(['msg_bbbb1111']))
    await quiet('the card was only read')
  })

  it('no reply: «Delivered»; its thread says «No replies» and lists no other message', async () => {
    const r = rig()
    const card = await open(r, '[SP · from cc-e0001005 · msg_cccc1111] Read messages', 'msg_cccc1111')
    await within(card).findByText('A message nobody answered')
    expect(chips(card)).toEqual(['Delivered'])
    fireEvent.click(button(card, 'Open thread'))
    expect(await within(card).findByText('No replies')).toBeTruthy()
    expect(within(card).queryByRole('list')).toBeNull()
    expect(buttons(card)).toEqual(['Close', 'Hide thread', 'Copy the id'])
    fireEvent.click(button(card, 'Hide thread'))
    expect(within(card).queryByText('No replies')).toBeNull()
    await quiet('the card was only read')
  })

  it('no write before an explicit action: a printed id, the pointer over it and over the card, opening it', async () => {
    const r = rig()
    // The id printed and the pointer moving over the terminal row.
    const links = await linksOf(r, 'Rule rl_a9306fb1 and msg_cccc1111')
    expect(links.map((l) => l.text)).toEqual(['rl_a9306fb1', 'msg_cccc1111'])
    for (const el of document.querySelectorAll('body > div:not([data-testid])')) {
      fireEvent.mouseMove(el, { clientX: 60, clientY: 5 })
      fireEvent.mouseLeave(el)
    }
    await quiet('the id printed and the pointer over it')

    for (const [row, id, words] of [['msg_cccc1111', 'msg_cccc1111', 'A message nobody answered'], ['Rule rl_a9306fb1', 'rl_a9306fb1', 'Keep replies in the inbox']]) {
      const card = await open(r, row, id)
      await within(card).findByText(words)
      for (const el of [card, ...within(card).getAllByRole('button')]) {
        fireEvent.mouseEnter(el); fireEvent.mouseOver(el); fireEvent.mouseMove(el); fireEvent.focus(el); fireEvent.mouseLeave(el)
      }
      await quiet(`${id}: opened and hovered`)
      if (id.startsWith('rl_')) {
        // The explicit action is the first write, and the mock sees it.
        fireEvent.click(button(card, 'Archive'))
        await waitFor(() => expect(nonGets).toEqual([['POST', '/api/rules/rl_a9306fb1/update']]))
      } else {
        fireEvent.keyDown(window, { key: 'Escape' })
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
      }
    }
  })
})

/* A right click on a link: a terminal of one row, ten pixels a cell, its screen under the pointer. */
function rightClickAt(r: Rig, text: string, want: string): boolean {
  const cells = [...text]
  const line = { length: cells.length, getCell: (x: number) => ({ getWidth: () => 1, getChars: () => cells[x] ?? '' }) }
  const el = document.createElement('div')
  el.className = 'xterm'
  const scr = document.createElement('div')
  scr.className = 'xterm-screen'
  scr.getBoundingClientRect = () => ({ left: 0, top: 0, width: cells.length * 10, height: 20, right: cells.length * 10, bottom: 20, x: 0, y: 0, toJSON: () => ({}) })
  el.appendChild(scr)
  document.body.appendChild(el)
  const term = { buffer: { active: { viewportY: 0, getLine: () => line } }, registerLinkProvider: () => ({ dispose: () => {} }), element: el, rows: 1, cols: cells.length } as unknown as Terminal
  act(() => r.slot.hooks.terminal?.(term, 'live'))
  const ev = new MouseEvent('contextmenu', { clientX: text.indexOf(want) * 10 + 15, clientY: 5 })
  Object.defineProperty(ev, 'target', { value: scr })
  let took = false
  act(() => { took = !!r.slot.hooks.contextMenu?.(ev) })
  return took
}

describe('a right click on a link', () => {
  const ROW = 'see https://example.com/a?b=1. card tk_e0001004 in src/app.ts:42 and plain words'

  it('a web address in a shell: copy it as printed, or open it', async () => {
    const r = rig('harbor', '')
    expect(rightClickAt(r, ROW, 'example.com')).toBe(true)
    const menu = await screen.findByRole('menu', { name: 'Link' })
    expect(within(menu).getAllByRole('menuitem').map((b) => b.textContent)).toEqual(['Copy the link', 'Open', 'Terminal menu…'])
    fireEvent.click(within(menu).getByRole('menuitem', { name: 'Copy the link' }))
    await waitFor(() => expect(clip).toEqual(['https://example.com/a?b=1']))
    expect(r.said).toEqual(['Link copied'])
    rightClickAt(r, ROW, 'example.com')
    fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Open' }))
    await waitFor(() => expect(opened).toEqual(['https://example.com/a?b=1']))
  })

  it('a task id: copy the id, copy its page\'s address, open its card', async () => {
    const r = rig('harbor', '')
    rightClickAt(r, ROW, 'tk_e0001004')
    const menu = await screen.findByRole('menu', { name: 'Link' })
    expect(within(menu).getAllByRole('menuitem').map((b) => b.textContent)).toEqual(['Copy the link', 'Copy the page address', 'Open', 'Terminal menu…'])
    fireEvent.click(within(menu).getByRole('menuitem', { name: 'Copy the link' }))
    await waitFor(() => expect(clip).toEqual(['tk_e0001004']))
    rightClickAt(r, ROW, 'tk_e0001004')
    fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Copy the page address' }))
    await waitFor(() => expect(clip.at(-1)).toBe(`${window.location.origin}/kanban?task=tk_e0001004`))
    expect(r.said.at(-1)).toBe('Page address copied')
    rightClickAt(r, ROW, 'tk_e0001004')
    fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Open' }))
    await waitFor(() => expect(screen.getByRole('dialog')).toHaveAccessibleName('Task tk_e0001004'))
  })

  it('a decision id: its page address is its project\'s and day\'s', async () => {
    const r = rig('harbor', '')
    rightClickAt(r, 'решение dc_0badc0de', 'dc_0badc0de')
    fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Copy the page address' }))
    await waitFor(() => expect(clip).toEqual([`${window.location.origin}/decisions#project=harbor&month=2026-11&day=2611-18`]))
  })

  it('a printed path: copy it, open it in the editor', async () => {
    const r = rig('harbor', '')
    rightClickAt(r, ROW, 'app.ts')
    fireEvent.click(within(await screen.findByRole('menu', { name: 'Link' })).getByRole('menuitem', { name: 'Copy the link' }))
    await waitFor(() => expect(clip).toEqual(['src/app.ts:42']))
    rightClickAt(r, ROW, 'app.ts')
    fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Open' }))
    await waitFor(() => expect(r.went).toEqual(['path:src/app.ts:42']))
  })

  it('no link in a shell: the screen\'s own menu, as before', () => {
    const r = rig('harbor', '')
    expect(rightClickAt(r, ROW, 'plain')).toBe(false)
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('in a chat: the link\'s items first, then the message\'s', async () => {
    const r = rig('harbor', 'cc-e0001005')
    rightClickAt(r, ROW, 'tk_e0001004')
    const menu = await screen.findByRole('menu')
    await waitFor(() => expect(menu).toHaveAccessibleName('Message not found in the chat record'))
    expect(within(menu).getAllByRole('menuitem').map((b) => b.textContent)).toEqual(['Copy the link', 'Copy the page address', 'Open', 'Copy', 'Terminal menu…'])
  })
})

describe('Antigravity ag- id clicks through like cc- and shows Antigravity', () => {
  it('opens an ag- chat card from a terminal row and from a commit card', async () => {
    const agCommit = { ...COMMIT, subject: 'Commit by agy', tasks: [], agent: 'ag-5555eeee' }
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      const p = String(url)
      if (p === '/api/agent/ag-5555eeee') {
        return answer({ agent: { agent_id: 'ag-5555eeee', agent_name: 'agy-chat', tool: 'antigravity', project: 'harbor', last_active: '2026-12-01T10:00:00', message_count: 5 } })
      }
      if (p.startsWith('/api/git/commit?')) return answer(agCommit)
      if (p.startsWith('/api/tasks/mentions/by-agent')) return answer({ agents: {} })
      if (p === '/api/terminal/sessions') return answer({ sessions: [] })
      if (p.startsWith('/api/ping/')) return answer({ state: 'idle' })
      return answer({})
    }))
    const r = rig('harbor', '')

    // Direct click on ag-5555eeee in terminal row opens chat card showing Antigravity and navigates to the chat.
    const dlg = await open(r, `See ag-5555eeee and ${SHA.slice(0, 7)}`, 'ag-5555eeee')
    expect(await within(dlg).findByText('Antigravity')).toBeTruthy()
    expect(await within(dlg).findByText('agy-chat')).toBeTruthy()
    fireEvent.click(within(dlg).getByRole('button', { name: /Open the chat in Slightly Parallel/i }))
    expect(opened.some((u) => u.includes('ag-5555eeee'))).toBe(true)

    // Clicking the commit hash shows ag-5555eeee as a clickable agent link that opens the chat card.
    const commitDlg = await open(r, `See ag-5555eeee and ${SHA.slice(0, 7)}`, SHA.slice(0, 7))
    fireEvent.click(await within(commitDlg).findByRole('button', { name: 'ag-5555eeee' }))
    expect(await screen.findByText('agy-chat')).toBeTruthy()
  })

  it('shows Antigravity in AgentDrill ResumePanel when tool is inferred from ag- prefix', async () => {
    vi.stubGlobal('fetch', vi.fn(() => answer({
      agent: { agent_id: 'ag-5555eeee', agent_name: 'agy-chat', tool: '', session_ref: '', cwd: '/repo', last_active: '2026-12-01' },
      scans: [], files: [], sessions: [],
    })))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <AgentDrillById agentId="ag-5555eeee" />
      </QueryClientProvider>,
    )
    fireEvent.click(await screen.findByRole('tab', { name: /resume/i }))
    expect(await screen.findByText('Antigravity')).toBeTruthy()
  })
})
