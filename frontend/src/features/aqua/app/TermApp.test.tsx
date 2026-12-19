import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { flushSync } from 'react-dom'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { WaitingMessage } from '../../../lib/waitingMessages'
import type { Feed } from '../../notes/page/data'
import type { EvidenceItem, WorkFile } from '../../project/kanban/evidenceItems'
import type { ControlCenterSnapshot } from '../../handover/contract'
import { snapshot } from '../../handover/testing/fixtures'
import type { AquaSession, Group } from './model'

// The live terminal is xterm on a socket: here a stub that says which terminal it is and types on request.
// A terminal kept mounted behind the one in front (TermApp KEEP_SCREENS) is a bare mark.
const mounted: string[] = []
/** Times each terminal was made (a mount, not a render): a switch back to a kept one makes none. */
const made: Record<string, number> = {}
vi.mock('../../terminal/Screen', async () => {
  const { useEffect } = await import('react')
  return {
  Screen: ({ sid, visible = true, onInput, onTitle }: { sid: string; visible?: boolean; onInput?: (d: string) => void; onTitle?: (t: string) => void }) => {
    mounted.push(sid)
    useEffect(() => { made[sid] = (made[sid] ?? 0) + 1 }, [sid])
    if (!visible) return <span data-testid="kept" data-sid={sid} />
    return (
      <>
        <button type="button" data-testid="screen" data-sid={sid} onClick={() => onInput?.('a')}>screen {sid}</button>
        <textarea className="xterm-helper-textarea" data-testid="xterm-input" data-sid={sid} aria-hidden />
        <button type="button" data-testid="osc" onClick={() => onTitle?.('hbr-2611-18')}>osc</button>
      </>
    )
  },
  }
})

import { TermApp } from './TermApp'
import { readAgentTerminals } from './agentTerminals'

let n = 0
const row = (p: Partial<AquaSession>): AquaSession => ({
  id: `t${++n}`, kind: 'resume', label: `chat ${n}`, project: 'harbor', cwd: '/w', command: '', agent_id: '', task_id: '',
  created: `2026-11-16T10:${String(n).padStart(2, '0')}`, backend: 'tmux', state: 'working', program: 'claude', last_output: 0, ...p,
})

interface World {
  enabled?: boolean
  readSessions?: () => Promise<Response>
  rename?: (label: string) => Promise<Response>
  sessions: AquaSession[]
  displayedSessions?: AquaSession[]
  actionSessions?: AquaSession[]
  groups?: Group[] | null
  restoreFailure?: boolean
  services?: Array<{ id: string; label: string; kind: string; state: string; reason: string; terminal_fallback?: boolean }>
  restore?: { needed: number; sessions: Array<{ id: string; label: string }> } | null
  /** The time routes: absent (404) unless given. */
  time?: { running: unknown[]; project: Record<string, number>; total: number; totalAgent?: number; working?: string[]; perProject?: Record<string, { today: number; week: number }> }
  /** GET /api/terminal/tabs: absent (404) unless given. */
  tabs?: Record<string, { title: string; agent_id: string; chat: Record<string, unknown> | null }>
  agentProfile?: Record<string, unknown>
  reviewTasks?: Array<{ id: string; title: string; project: string; status: string; agent_done_by: string; agent_done_note: string; handover_note_id?: string }>
  changeSleep?: (id: string, sleep: boolean) => Promise<Response>
  sendMessage?: (body: { request_id?: string }) => Promise<Response>
  noteFeed?: Feed
  /** GET /api/control-center: an empty desk unless given. */
  controlCenter?: ControlCenterSnapshot
  evidence?: { evidence: EvidenceItem[]; work: { commit_list: Array<{ sha: string; subject: string }>; files?: WorkFile[] } }
  pingStatuses?: Record<string, unknown>
  waitingMessages?: WaitingMessage[]
  drafts?: Array<{ id: string; agent_id: string; terminal_id?: string; lossy?: boolean; restored?: boolean }>
  forceDeliveryNotice?: { agent_id: string; minutes: number }
}
let world: World
const posts: Array<[string, unknown]> = []

function answer(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }))
}

beforeEach(() => {
  n = 0
  mounted.length = 0
  for (const k of Object.keys(made)) delete made[k]
  posts.length = 0
  localStorage.clear()
  sessionStorage.clear()
  Object.defineProperty(window, 'innerWidth', { value: 1680, configurable: true })
  Object.defineProperty(window, 'innerHeight', { value: 1000, configurable: true })
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = String(url)
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body ?? '{}'))
      posts.push([path, body])
      if (world.changeSleep && /\/(sleep|wake)$/.test(path)) return world.changeSleep(path.split('/')[4]!, path.endsWith('/sleep'))
      if (path === '/api/messages' && world.sendMessage) return world.sendMessage(body)
      if (path === '/api/terminal/restore' && world.restoreFailure) return answer({ detail: 'test server unavailable' }, 500)
      if (path === '/api/terminal/restore') return answer({ results: [{ id: 'r1', label: 'release-notes', ok: true }, { id: 'r2', label: 'api-limits', ok: false, error: 'the session id is gone' },
        { id: 'r3', label: 'trusted-folder', ok: false, status: 'waiting', error: 'waiting for a trust decision' }] })
      if (path === '/api/terminal/groups') {
        const group = { id: 'g9', name: body.name, color: body.color, project: body.project }
        world.groups?.push(group)
        return answer({ group })
      }
      if (path.endsWith('/group')) {
        const session = world.sessions.find((s) => s.id === path.split('/')[4])!
        session.group = body.group
        return answer({ session })
      }
      if (path.endsWith('/rename')) {
        if (world.rename) return world.rename(body.label)
        const session = world.sessions.find((s) => s.id === path.split('/')[4])!
        session.label = body.label
        return answer({ session })
      }
      if (path.endsWith('/resume-agent')) return answer({ status: 'waiting', reason: 'Waiting for folder trust' })
      if (path.endsWith('/capture')) return answer({ text: '$ make test\n41 passed' })
      if (path.endsWith('/wake') && body.shell === true) {
        const id = path.split('/')[4]
        world.sessions = world.sessions.map((s) => s.id === id ? { ...s, state: 'shell' } : s)
      }
      return answer({ ok: true })
    }
    if (path === '/api/terminal/state') {
      return answer({ enabled: world.enabled ?? true, supported: true, tmux: true, token: 'tok', open_shell: true, font_size: 13, scrollback: 1000, editor: '', agent: 'claude', projects: { harbor: '/h', kelp: '/k', lumen: '/l' } })
    }
    if (path === '/api/terminal/sessions' && world.readSessions) return world.readSessions()
    if (path === '/api/agents/ping-status') return answer(world.pingStatuses ?? {})
    if (path === '/api/messages/waiting' && world.waitingMessages) {
      return answer({ total: world.waitingMessages.length, messages: world.waitingMessages })
    }
    if (path === '/api/terminal/services') return world.services ? answer({ services: world.services }) : answer({}, 404)
    if (path === '/api/terminal/sessions') return answer({ sessions: world.displayedSessions ?? world.sessions, counts: {} })
    if (path === '/api/terminal/sessions?fresh=true') return answer({ sessions: world.actionSessions ?? world.sessions })
    if (path === '/api/terminal/tabs') return world.tabs ? answer({ tabs: world.tabs }) : answer({ detail: 'Not Found' }, 404)
    if (path === '/api/terminal/agents') return answer({ agents: { claude: true, codex: true, opencode: false } })
    if (path.startsWith('/api/terminal/project-agents?project=')) {
      const now = Date.now() / 1000
      return answer({ days: 14, agents: [
        { agent_id: 'cc-old', name: 'old chat', tool: 'claude-code', resumable: true, last_active: now - 86400, turns_7d: 2, times: [now - 2 * 86400, now - 86400] },
        { agent_id: 'cc-a', name: 'hbr', tool: 'claude-code', resumable: true, last_active: now - 60, turns_7d: 1, times: [now - 60] },
      ] })
    }
    if (path === '/api/terminal/resume/cc-old') return answer({ cwd: '/h', resume_revision: 'rev1' })
    if (path.startsWith('/api/terminal/branch/')) return answer({ command: 'cd /h && claude -r ref --fork-session', project: 'harbor', name: 'x' })
    if (path === '/api/agents/codex-current/profile' && world.agentProfile) return answer(world.agentProfile)
    if (path === '/api/tasks?review_queue=yes') {
      return answer({ tasks: world.reviewTasks ?? [], total: world.reviewTasks?.length ?? 0 })
    }
    if (path.startsWith('/api/control-center')) return answer(world.controlCenter ?? { cards: [], batches: [], counts: {} })
    if (path.startsWith('/api/notes/feed')) return answer(world.noteFeed ?? { notes: [], comments: [], marks: { ticks: {}, answers: {}, copied: {} }, entities: {}, projects: [] })
    if (path.match(/^\/api\/tasks\/tk_[0-9a-f]{8}\/evidence$/)) {
      return answer(world.evidence ?? { evidence: [], work: { commit_list: [] } })
    }
    if (path.startsWith('/api/tasks?project=')) return answer({ tasks: [{ id: 'tk_1', title: 'Fix the bill', status: 'todo' }, { id: 'tk_2', title: 'Old', status: 'done' }] })
    if (path === '/api/terminal/groups') return world.groups ? answer({ groups: world.groups }) : answer({ detail: 'Not Found' }, 404)
    if (path === '/api/terminal/drafts') {
      return answer({
        drafts: world.drafts ?? [],
        ...(world.forceDeliveryNotice ? { force_delivery_notice: world.forceDeliveryNotice } : {}),
      })
    }
    if (path === '/api/terminal/restore') return world.restore ? answer(world.restore) : answer({ detail: 'Not Found' }, 404)
    if (path.startsWith('/api/pins') || path.startsWith('/api/carries') || path.startsWith('/api/forks')) return answer({ items: [] })
    if (path.startsWith('/api/sessions')) return answer({ sessions: [] })
    if (world.time && path === '/api/time/running') return answer({ running: world.time.running })
    if (world.time && path === '/api/time/summary') return answer({ today_min: world.time.total, week_min: world.time.total, per_project_min: world.time.perProject })
    if (world.time && path === '/api/time/summary?agent_work=true') return answer({ today_min: world.time.total, today_agent_min: world.time.totalAgent })
    if (world.time && path.startsWith('/api/time/summary?project=')) return answer({ today_min: world.time.project[new URL(path, 'http://x').searchParams.get('project')!] ?? 0 })
    if (world.time && path === '/api/time/auto') return answer({ working: (world.time.working ?? []).map((p) => ({ project: p, entry_id: 'tm_a', task_id: '', top: 100 })), away: [], modes: {}, default_mode: 'remind' })
    return answer({ detail: 'Not Found' }, 404)
  }))
})
afterEach(() => { vi.unstubAllGlobals(); delete (window as unknown as { spWindow?: unknown }).spWindow })

function page(q = '') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={[`/term${q}`]}><TermApp /></MemoryRouter></QueryClientProvider>)
}
const frame = () => screen.getByRole('dialog', { name: /^Window: / })
const at = (side: 'left' | 'right') => {
  const b = frame().querySelector(`[data-toggle="${side}"]`) as HTMLElement
  return parseInt(frame().style.left || '0', 10) + parseInt(b.style.left, 10)
}
const key = (code: string, mods: { alt?: boolean; ctrl?: boolean; shift?: boolean } = {}) =>
  fireEvent.keyDown(window, { code, key: code, altKey: !!mods.alt, ctrlKey: !!mods.ctrl, shiftKey: !!mods.shift })

describe('SP Aqua at /term', () => {
  it('announces keep-alive on the focusable tab only for enrolled chats', async () => {
    world = { sessions: [row({ label: 'Enrolled', agent_id: 'cc-a' }), row({ label: 'Other', agent_id: 'cc-b' })], pingStatuses: { 'cc-a': { state: 'eligible', next_at: null } } }
    page()
    const tab = await screen.findByRole('tab', { name: /Enrolled.*Keep-alive enabled/ })
    tab.focus()
    expect(tab).toHaveFocus()
    expect(screen.getByRole('tab', { name: /Other/ })).not.toHaveAccessibleName(/Keep-alive enabled/)
  })

  it('says in one line how to turn the terminal on when it is off', async () => {
    world = { enabled: false, sessions: [] }
    page()
    expect(await screen.findByText('python3 sp.py terminal on')).toBeTruthy()
    expect(screen.queryByRole('tablist')).toBeNull()
  })

  it('at rest: the current workspace as tabs with state dots, the others folded behind +N with a waiting marker, one terminal mounted; the last ones in front stay mounted, hidden', async () => {
    const a = row({ label: 'calendar-overlap' })
    const b = row({ label: 'api-limits', state: 'waiting' })
    const c = row({ project: 'kelp', label: 'release-0.9', state: 'waiting' })
    const z = row({ label: 'dusty', asleep: true, state: 'asleep' })
    world = { sessions: [a, b, c, z] }
    page()
    await screen.findAllByRole('tab')
    const tabs = screen.getByRole('tablist', { name: 'Chats' })
    expect(within(tabs).getAllByRole('tab').map((x) => x.textContent)).toEqual(['calendar-overlap', 'api-limits', 'dusty'])
    expect(within(tabs).getByRole('tab', { name: /api-limits/ }).querySelector('[aria-label="your turn"]')).toBeTruthy()
    const more = screen.getByRole('button', { name: /\+1/ })
    expect(more.querySelector('[aria-label="your turn"]')).toBeTruthy()
    expect(new Set(mounted)).toEqual(new Set([a.id]))
    fireEvent.click(within(tabs).getByRole('tab', { name: /api-limits/ }))
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(b.id)
    expect(screen.getAllByTestId('screen')).toHaveLength(1)
    // The tab left stays mounted, hidden, outside .aqua-screen: back to it is no reconnect.
    const kept = screen.getByTestId('kept')
    expect(kept.getAttribute('data-sid')).toBe(a.id)
    expect(kept.closest('.aqua-screen')).toBeNull()
    expect(screen.getByTestId('screen').closest('.aqua-screen')).toBeTruthy()
    fireEvent.click(within(tabs).getByRole('tab', { name: /calendar-overlap/ }))
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a.id)
    expect(screen.getByTestId('kept').getAttribute('data-sid')).toBe(b.id)
    expect(made).toEqual({ [a.id]: 1, [b.id]: 1 })
    // a sleeping chat has no terminal: a Wake in its place
    fireEvent.click(within(tabs).getByRole('tab', { name: /dusty/ }))
    expect(screen.queryByTestId('screen')).toBeNull()
    expect(screen.getByText(/dusty is asleep/)).toBeTruthy()
    expect(screen.getByText(/dusty is asleep/).closest('.aqua-screen')).toBeTruthy()
  })

  it.each(['working', 'asleep', 'ended'] as const)('marks the rendered recipient tab when it is %s', async (state) => {
    const recipient = row({ label: 'recipient', agent_id: 'cc-recipient', state, asleep: state === 'asleep' })
    const unrelated = row({ label: 'unrelated', agent_id: 'cc-other' })
    world = { sessions: [unrelated, recipient], waitingMessages: [
      { id: 'msg_waiting', from_agent: 'cc-sender', to_agent: recipient.agent_id, sent_at: '2026-11-16T10:00:00', reason: 'inbox' },
    ] }
    page()
    const tab = await screen.findByRole('tab', { name: /recipient/ })
    expect(await within(tab).findByText('1 waiting')).toBeTruthy()
    expect(within(screen.getByRole('tab', { name: /unrelated/ })).queryByText('1 waiting')).toBeNull()
  })

  it('keeps the failed terminal restore and its recoverable draft visible together', async () => {
    const failed = row({ label: 'failed chat', state: 'ended', restore_status: 'failed',
      restore_reason: 'The saved conversation is unavailable.', agent_id: 'cc-failed' })
    world = { sessions: [failed], drafts: [{ id: failed.id, agent_id: failed.agent_id }] }
    page()
    fireEvent.click(await screen.findByRole('tab', { name: /failed chat/ }))
    expect(await screen.findByRole('button', { name: 'Restore draft' })).toBeVisible()
    expect(screen.getByText('The saved conversation is unavailable.', { selector: 'div[role="status"]' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Copy draft' })).toBeVisible()
    expect(screen.queryByTestId('screen')).toBeNull()
  })

  it('shows force-delivery notice even when the matching lossy draft tab is closed or asleep', async () => {
    // Case 1: matching lossy copy belongs to a closed tab -> standalone notice with agent_id and Got it on active tab.
    const active = row({ label: 'other chat', agent_id: 'ag-11aa22bb' })
    world = {
      sessions: [active],
      drafts: [{ id: 'lossy-t99cc88dd-1000-abcd', terminal_id: 't99cc88dd', agent_id: 'ag-99cc88dd', lossy: true, restored: true }],
      forceDeliveryNotice: { agent_id: 'ag-99cc88dd', minutes: 45 },
    }
    page()
    expect(await screen.findByText(/Force draft delivery ran after 45 min/i)).toBeVisible()
    expect(screen.getByText('ag-99cc88dd')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Got it' })).toBeVisible()

    // Case 2: matching lossy copy's tab is asleep (both when backgrounded and when selected).
    cleanup()
    const sleeper = row({ id: 't99cc88dd', label: 'sleeping chat', agent_id: 'ag-99cc88dd', state: 'asleep', asleep: true })
    world = {
      sessions: [active, sleeper],
      drafts: [{ id: 'lossy-t99cc88dd-1000-abcd', terminal_id: 't99cc88dd', agent_id: 'ag-99cc88dd', lossy: true, restored: true }],
      forceDeliveryNotice: { agent_id: 'ag-99cc88dd', minutes: 45 },
    }
    page()
    // While 'other chat' is active and 'sleeping chat' is in background, notice is still visible on active tab.
    expect(await screen.findByText(/Force draft delivery ran after 45 min/i)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Got it' })).toBeVisible()
    // Switching to the sleeping tab itself mounts its DraftRecovery with the embedded notice and Got it.
    fireEvent.click(screen.getByRole('tab', { name: /sleeping chat/ }))
    expect(await screen.findByText(/sleeping chat is asleep/i)).toBeVisible()
    expect(screen.getByText(/Force draft delivery ran after 45 min/i)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Got it' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeVisible()
  })

  it('shows only one force-delivery notice and Got it across split panes for the same agent while keeping both Copy draft buttons', async () => {
    const leftTab = row({ id: 't11aa22bb', label: 'left tab', agent_id: 'ag-99cc88dd' })
    const rightTab = row({ id: 't22bb33cc', label: 'right tab', agent_id: 'ag-99cc88dd' })
    world = {
      sessions: [leftTab, rightTab],
      drafts: [
        { id: 'lossy-t11aa22bb-1000-aaaa', terminal_id: 't11aa22bb', agent_id: 'ag-99cc88dd', lossy: true, restored: true },
        { id: 'lossy-t22bb33cc-2000-bbbb', terminal_id: 't22bb33cc', agent_id: 'ag-99cc88dd', lossy: true, restored: true },
      ],
      forceDeliveryNotice: { agent_id: 'ag-99cc88dd', minutes: 45 },
    }
    page()
    expect(await screen.findByText(/Force draft delivery ran after 45 min/i)).toBeVisible()
    fireEvent.contextMenu(screen.getByRole('tab', { name: /right tab/ }))
    fireEvent.click(screen.getByText('Open on the right'))
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Copy draft' })).toHaveLength(2))
    expect(screen.getAllByText(/Force draft delivery ran after 45 min/i)).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: 'Got it' })).toHaveLength(1)
  })

  it('shows how long a ping and a message have waited on the draft in their tab', async () => {
    const recipient = row({ label: 'draft holder', agent_id: 'cc-recipient' })
    const otherTab = row({ label: 'another tab', agent_id: recipient.agent_id })
    const since = new Date(Date.now() - 125_000).toISOString()
    world = { sessions: [recipient, otherTab], pingStatuses: {
      [recipient.agent_id]: { state: 'waiting_draft', next_at: null, terminal_id: recipient.id, waiting_since: since },
    }, waitingMessages: [
      { id: 'msg_draft', from_agent: 'cc-sender', to_agent: recipient.agent_id, sent_at: since, reason: 'draft', age_seconds: 125 },
    ] }
    page()

    const tab = await screen.findByRole('tab', { name: /draft holder/ })
    expect(await within(tab).findByLabelText('Ping waiting · Your draft is in the input line · 2 min')).toBeVisible()
    expect(within(tab).getByText('1 waiting')).toHaveAttribute('title', expect.stringContaining('2 min'))
    expect(within(screen.getByRole('tab', { name: /another tab/ })).queryByLabelText(/Ping waiting/)).toBeNull()
  })

  it('opens Handovers as a third space, the Control Center 3 × 3, without losing the terminal', async () => {
    const shell = row({})
    world = { sessions: [shell], controlCenter: snapshot() }
    page()
    await screen.findByTestId('screen')
    fireEvent.click(screen.getByRole('button', { name: 'Handovers' }))
    expect(await screen.findByText('Сохранять черновик заметки каждые 30 секунд?')).toBeVisible()
    expect(screen.getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['To launch3', 'Doing2', 'To accept4'])
    expect(screen.getByTestId('screen')).not.toBeVisible()
    const card = document.querySelector<HTMLElement>('[data-card="tk_0000a005"]')!
    fireEvent.click(within(card).getByRole('button', { name: 'Answer & Resume' }))
    await waitFor(() => expect(posts).toContainEqual(['/api/tasks/tk_0000a005/verdict', expect.objectContaining({
      action: 'answer_and_resume', expected_submission_id: 'sub_0000a005',
      choice_answers: [{ question_id: 'q_v1', selected_indices: [0] }, { question_id: 'q_v2', selected_indices: [0] }],
    })]))
    fireEvent.click(screen.getByRole('button', { name: 'Terminal' }))
    expect(screen.getByTestId('screen')).toBeVisible()
    expect(made[shell.id]).toBe(1)
  })

  it('reads a summary note of the Control Center in a window over the terminal window', async () => {
    world = { sessions: [row({})], controlCenter: snapshot() }
    page()
    await screen.findByTestId('screen')
    fireEvent.click(screen.getByRole('button', { name: 'Handovers' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Сдача каталога и шапки' }))
    const note = screen.getByRole('dialog', { name: 'nt_801aa001' })
    fireEvent.click(within(note.querySelector<HTMLElement>('[data-section="tk_0000a003"]')!).getByRole('button', { name: 'Accept → Done' }))
    await waitFor(() => expect(posts).toContainEqual(['/api/tasks/tk_0000a003/verdict', expect.objectContaining({ action: 'accept_to_done' })]))
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: 'nt_801aa001' })).toBeNull()
  })

  it('keeps the first terminal when the second tab is clicked as soon as the first one appears', async () => {
    const a = row({ label: 'calendar-overlap' })
    const b = row({ label: 'api-limits' })
    world = { sessions: [a, b] }
    const observer = new MutationObserver(() => {
      if (screen.queryByTestId('screen')?.getAttribute('data-sid') !== a.id) return
      const next = screen.queryByRole('tab', { name: /api-limits/ })
      if (!next) return
      observer.disconnect()
      // Commit the click before queued passive state updates can mask a remount.
      flushSync(() => next.click())
    })
    observer.observe(document.body, { childList: true, subtree: true })
    try {
      page()
      await waitFor(() => expect(screen.getByTestId('screen')).toHaveAttribute('data-sid', b.id))
      expect(screen.queryByTestId('kept')).toHaveAttribute('data-sid', a.id)
      expect(made).toEqual({ [a.id]: 1, [b.id]: 1 })
    } finally {
      observer.disconnect()
    }
  })

  it('opens first on the workspace of a chat waiting on you, else of the newest terminal', async () => {
    world = { sessions: [row({ project: 'kelp', label: 'release-0.9', state: 'waiting' }), row({ label: 'calendar-overlap' })] }
    const one = page()
    await screen.findAllByRole('tab')
    expect(screen.getAllByRole('tab').map((x) => x.textContent)).toEqual(['release-0.9'])
    one.unmount()
    world = { sessions: [row({ project: 'kelp', label: 'release-0.9' }), row({ label: 'calendar-overlap' })] }
    page()
    await screen.findAllByRole('tab')
    expect(screen.getAllByRole('tab').map((x) => x.textContent)).toEqual(['calendar-overlap'])
  })

  it('does not attach to an ended terminal by itself: it offers to start it again or open a shell in it', async () => {
    const a = row({ label: 'etl-nightly', state: 'ended', asleep: false })
    world = { sessions: [a] }
    page()
    expect(await screen.findByText('etl-nightly ended.')).toBeTruthy()
    expect(screen.queryByTestId('screen')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Start it again' }))
    await waitFor(() => expect(posts.find(([p]) => p === `/api/terminal/sessions/${a.id}/wake`)).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Open a shell in it' }))
    expect((await screen.findByTestId('screen')).getAttribute('data-sid')).toBe(a.id)
    expect(posts).toContainEqual([`/api/terminal/sessions/${a.id}/wake`, { actor: 'operator', shell: true }])
  })

  it('goes to another workspace from the folded list', async () => {
    const c = row({ project: 'kelp', label: 'release-0.9' })
    world = { sessions: [row({ label: 'calendar-overlap' }), c] }
    page()
    fireEvent.click(await screen.findByRole('button', { name: /\+1/ }))
    fireEvent.click(within(screen.getByRole('menu', { name: 'The other workspaces, folded' })).getByRole('menuitem', { name: /kelp/ }))
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).getAllByRole('tab').map((x) => x.textContent)).toEqual(['release-0.9'])
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(c.id)
  })

  it('counts the keys typed in a terminal and sends the count, never the text', async () => {
    const a = row({})
    world = { sessions: [a] }
    page()
    fireEvent.click(await screen.findByTestId('screen'))
    await waitFor(() => expect(posts.find(([p]) => p === '/api/terminal/typing')).toBeTruthy())
    const [, body] = posts.find(([p]) => p === '/api/terminal/typing')!
    expect(body).toMatchObject({ sid: a.id, keys: 1 })
    expect(JSON.stringify(body)).not.toContain('"a"')
  })

  it('a terminal opened from "+" comes to the front, though the list does not have it yet', async () => {
    const a = row({ label: 'calendar-overlap' })
    world = { sessions: [a] }
    const fresh = row({ kind: 'shell', label: 'harbor', state: 'shell', role: 'shell' } as Partial<AquaSession>)
    const base = (fetch as unknown as { getMockImplementation: () => (u: string, i?: RequestInit) => Promise<Response> }).getMockImplementation()
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      if (String(url) === '/api/terminal/sessions' && init?.method === 'POST') {
        // The server has it from now on; the page's list learns it on its next read.
        world.sessions = [a, fresh]
        return answer({ session: fresh, existing: false }, 201)
      }
      return base(url, init)
    }))
    page()
    expect((await screen.findByTestId('screen')).getAttribute('data-sid')).toBe(a.id)
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Plain terminal/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(fresh.id))
    const tabs = screen.getByRole('tablist', { name: 'Chats' })
    await waitFor(() => expect(within(tabs).getByRole('tab', { name: /^harbor/ }).getAttribute('aria-selected')).toBe('true'))
  })

  it('the workspaces button goes round: the chat, its workspace, every workspace, the chat', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    const { container } = page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const level = () => container.querySelector('[data-level]')?.getAttribute('data-level')
    const button = screen.getByRole('button', { name: 'Workspaces' })
    expect(level()).toBe('chat')
    fireEvent.click(button); expect(level()).toBe('ws')
    fireEvent.click(button); expect(level()).toBe('all')
    fireEvent.click(button); expect(level()).toBe('chat')
  })

  it('reads the inspector chat from resolved tab data and labels its branches', async () => {
    const current = row({ label: 'current terminal', state: 'waiting' })
    const linked = row({ agent_id: 'cc-with-title', label: 'linked terminal' })
    world = {
      sessions: [current, linked],
      tabs: { [current.id]: { title: '', agent_id: 'codex-current', chat: null } },
      agentProfile: {
        tasks: [], parent: null, helpers: [], links: [],
        children: [
          { agent_id: 'cc-named', agent_name: 'Release review', chat_title: 'Review draft' },
          { agent_id: 'cc-with-title', agent_name: 'cc-with-title', chat_title: 'Check keyboard navigation' },
          { agent_id: 'cc-unnamed', agent_name: 'cc-unnamed', chat_title: ' ' },
        ],
      },
    }
    page()
    await screen.findByTestId('screen')
    fireEvent.click(screen.getByRole('button', { name: 'Right sidebar' }))
    const sidebar = within(screen.getByRole('complementary', { name: 'Right sidebar' }))
    fireEvent.click(sidebar.getByRole('button', { name: 'Linked chats and branches' }))
    const titled = await sidebar.findByText('Check keyboard navigation')
    expect(sidebar.getByText('Release review')).toBeVisible()
    expect(sidebar.getByText('cc-unnamed')).toBeVisible()
    expect(titled.title).toBe(linked.agent_id)
    fireEvent.click(within(titled.closest('li')!).getByRole('button', { name: / Open$/ }))
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(linked.id)
  })

  it('opens the sidebars with alt+[ and alt+]; in a browser the toggles never move', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const start = { l: at('left'), r: at('right') }
    key('BracketLeft', { alt: true })
    expect(screen.getByRole('complementary', { name: 'Left sidebar' })).toBeTruthy()
    expect(within(screen.getByRole('navigation', { name: 'Workspaces' })).getByText('harbor')).toBeTruthy()
    key('BracketRight', { alt: true })
    expect(screen.getByRole('complementary', { name: 'Right sidebar' })).toBeTruthy()
    expect(at('left')).toBe(start.l)
    expect(at('right')).toBe(start.r)
    key('BracketLeft', { alt: true })
    expect(screen.queryByRole('complementary', { name: 'Left sidebar' })).toBeNull()
    expect(at('right')).toBe(start.r)
  })

  it('opens window settings in place of the left sidebar and restores it on close', async () => {
    const sent: unknown[] = []
    ;(window as unknown as { spWindow: unknown }).spWindow = { postMessage: (m: unknown) => sent.push(m) }
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    fireEvent.click(screen.getByRole('button', { name: 'Left sidebar' }))
    expect(screen.getByRole('navigation', { name: 'Workspaces' })).toBeTruthy()
    sent.length = 0
    fireEvent.click(screen.getByRole('button', { name: 'Window settings' }))
    expect(screen.queryByRole('navigation', { name: 'Workspaces' })).toBeNull()
    const settings = screen.getByRole('complementary', { name: 'Window settings' })
    expect(within(settings).getByRole('checkbox', { name: 'Instant motion' })).toBeTruthy()
    expect(within(settings).getByText('Keys')).toBeTruthy()
    fireEvent.click(within(settings).getByText('Colour scheme'))
    expect(within(settings).getByRole('radiogroup', { name: 'Colour scheme' })).toBeTruthy()
    key('Escape')
    expect(screen.queryByRole('complementary', { name: 'Window settings' })).toBeNull()
    expect(screen.getByRole('navigation', { name: 'Workspaces' })).toBeTruthy()
    expect(sent.filter((m) => (m as { op: string }).op === 'grow')).toEqual([])
  })

  it('sets the title and tab row heights independently', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    const view = page()
    const tabs = await screen.findByRole('tablist', { name: 'Chats' })
    const titleRow = frame().querySelector<HTMLElement>('[data-window-title]')!
    const tabRow = tabs.closest<HTMLElement>('[data-window-tabs]')!
    fireEvent.click(screen.getByRole('button', { name: 'Window settings' }))
    const settings = screen.getByRole('complementary', { name: 'Window settings' })
    fireEvent.change(within(settings).getByLabelText('Title row height'), { target: { value: '2' } })
    expect(titleRow.style.height).toBe('17px')
    expect(tabRow.style.height).toBe('32px')
    fireEvent.change(within(settings).getByLabelText('Tab row height'), { target: { value: '1.5' } })
    expect(tabRow.style.height).toBe('21px')
    view.unmount()
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    expect(frame().querySelector<HTMLElement>('[data-window-title]')?.style.height).toBe('17px')
    expect(frame().querySelector<HTMLElement>('[data-window-tabs]')?.style.height).toBe('21px')
  })

  it('in the app window a sidebar grows the window through the bridge, and close and minimise are there', async () => {
    const sent: unknown[] = []
    ;(window as unknown as { spWindow: unknown }).spWindow = { postMessage: (m: unknown) => sent.push(m) }
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    key('BracketLeft', { alt: true })
    expect(sent).toContainEqual({ op: 'grow', left: 236, right: 0 })
    key('BracketLeft', { alt: true })
    expect(sent).toContainEqual({ op: 'grow', left: -236, right: 0 })
    fireEvent.click(screen.getByRole('button', { name: 'Close the window' }))
    expect(sent).toContainEqual({ op: 'close' })
    fireEvent.click(screen.getByRole('button', { name: 'Enter fullscreen' }))
    expect(sent).toContainEqual({ op: 'fullscreen' })
    expect(sent.some((m) => (m as { op: string }).op === 'title')).toBe(true)
    // The window buttons stand outside the title row's controls, which leave them their room:
    // the controls' container measures the same room as in a browser tab.
    const close = screen.getByRole('button', { name: 'Close the window' })
    expect(close.closest('[data-window-title-controls]')).toBeNull()
    expect(close.closest('[data-window-buttons]')).not.toBeNull()
    const controls = document.querySelector<HTMLElement>('[data-window-title-controls]')!
    expect(parseFloat(controls.style.right) - parseFloat(document.querySelector<HTMLElement>('[data-window-buttons]')!.style.right)).toBe(76)
  })

  it('a sidebar opened and closed at once leaves the terminal its full width (no stale "the window never answered")', async () => {
    // A window that answers quickly, as on Windows: the resize comes a moment
    // after the message (the main process is another process), well before the
    // next key; four keys take less than the half second the page waits for
    // a window that cannot grow.
    ;(window as unknown as { spWindow: unknown }).spWindow = {
      postMessage: (m: { op: string; left?: number; right?: number }) => {
        if (m.op !== 'grow') return
        setTimeout(() => {
          Object.defineProperty(window, 'innerWidth', { value: window.innerWidth + (m.left ?? 0) + (m.right ?? 0), configurable: true })
          window.dispatchEvent(new Event('resize'))
        }, 5)
      },
    }
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const termW = () => parseInt((frame().querySelector('[data-level]') as HTMLElement).style.width, 10)
    const w0 = termW()
    const answered = () => act(() => new Promise((r) => setTimeout(r, 30)))
    for (const code of ['BracketLeft', 'BracketRight', 'BracketLeft', 'BracketRight']) {
      key(code, { alt: true })
      await answered()
      expect(termW()).toBe(w0)
    }
    expect(window.innerWidth).toBe(1680)
    expect(termW()).toBe(w0)
    await act(() => new Promise((r) => setTimeout(r, 700)))
    expect(termW()).toBe(w0)
  })

  it('a window that cannot grow: the terminal gives up the room for the sidebar itself', async () => {
    ;(window as unknown as { spWindow: unknown }).spWindow = { postMessage: () => {} }
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const termW = () => parseInt((frame().querySelector('[data-level]') as HTMLElement).style.width, 10)
    const w0 = termW()
    key('BracketLeft', { alt: true })
    await act(() => new Promise((r) => setTimeout(r, 700)))
    expect(termW()).toBe(w0 - 236)
    key('BracketLeft', { alt: true })
    await act(() => new Promise((r) => setTimeout(r, 700)))
    expect(termW()).toBe(w0)
  })

  it('keeps the grid when the previous native resize arrives during a sidebar close', async () => {
    ;(window as unknown as { spWindow: unknown }).spWindow = { postMessage: () => {} }
    world = { sessions: [row({ label: 'calendar-overlap' })] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const gridWidth = () => (frame().querySelector('[data-level]') as HTMLElement).style.width
    const viewport = (width: number) => Object.defineProperty(window, 'innerWidth', { value: width, configurable: true })
    const resized = () => act(() => { window.dispatchEvent(new Event('resize')) })
    const width = gridWidth()

    key('BracketRight', { alt: true })
    expect(screen.getByRole('complementary', { name: 'Right sidebar' })).toBeTruthy()
    viewport(2020)
    key('BracketRight', { alt: true })
    expect(screen.queryByRole('complementary', { name: 'Right sidebar' })).toBeNull()
    expect(gridWidth()).toBe(width)

    resized()
    expect(gridWidth()).toBe(width)
    viewport(1680)
    resized()
    expect(gridWidth()).toBe(width)
    viewport(1700)
    resized()
    expect(gridWidth()).toBe('1700px')
  })

  it('has no close or minimise in a browser', async () => {
    world = { sessions: [row({})] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    expect(screen.queryByRole('button', { name: 'Close the window' })).toBeNull()
  })

  it('steps out to the workspace (text tiles, sleeping row, servers), then every workspace, and back with Esc', async () => {
    const k = row({ project: 'kelp', label: 'release-0.9' })
    const a = row({ label: 'calendar-overlap' })
    world = { sessions: [a, row({ label: 'dusty', asleep: true }), row({ label: 'web', role: 'server', kind: 'shell' }), k] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const body = () => frame().querySelector('[data-level]')!
    key('ArrowUp', { ctrl: true, shift: true })
    expect(body().getAttribute('data-level')).toBe('ws')
    expect(await screen.findByText(/41 passed/)).toBeTruthy()
    expect(within(screen.getByRole('list', { name: 'Asleep' })).getByText('dusty')).toBeTruthy()
    key('ArrowUp', { ctrl: true, shift: true })
    expect(body().getAttribute('data-level')).toBe('all')
    expect(screen.getByRole('region', { name: 'kelp' })).toBeTruthy()
    key('Escape')
    expect(body().getAttribute('data-level')).toBe('ws')
    key('Escape')
    expect(body().getAttribute('data-level')).toBe('chat')
  })

  it.each([true, false])('counts only confirmed workspace changes and retries the refused chat (sleep=%s)', async (sleep) => {
    const a = row({ label: 'first chat', asleep: !sleep })
    const b = row({ label: 'second chat', asleep: !sleep })
    const calls: string[] = []
    let approve!: () => void
    const firstBatch = sleep ? [a, b] : [b]
    world = { sessions: firstBatch, displayedSessions: firstBatch, changeSleep: async (id, asleep) => {
      calls.push(id)
      if (id === b.id && calls.length === firstBatch.length) return answer({ detail: 'busy' }, 409)
      if (calls.length === firstBatch.length + 1) await new Promise<void>((resolve) => { approve = resolve })
      world.sessions = world.sessions.map((s) => s.id === id ? { ...s, asleep } : s)
      return answer({ session: world.sessions.find((s) => s.id === id) })
    } }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    key('ArrowUp', { ctrl: true, shift: true })
    const action = () => screen.getAllByRole('button', { name: sleep ? 'Sleep the workspace' : 'Wake the workspace' }).at(-1)!
    fireEvent.click(action())
    const success = sleep ? '1 chat put to sleep' : '1 chat woken'
    await waitFor(() => {
      const status = screen.getByRole('status')
      expect(status).toHaveTextContent(sleep ? success : '0 chats woken')
      expect(status).toHaveTextContent('second chat (busy)')
    })
    fireEvent.click(action())
    fireEvent.click(action())
    await waitFor(() => expect(calls).toEqual([...firstBatch.map((s) => s.id), b.id]))
    await act(async () => approve())
    await waitFor(() => {
      const status = screen.getByRole('status')
      expect(status).toHaveTextContent(success)
      expect(status).not.toHaveTextContent('second chat')
    })
  })

  it('folds the title row with alt+T: a thin row that a click unfolds, the toggles half as wide in the tab strip', async () => {
    world = { sessions: [row({})] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    const toggle = () => frame().querySelector('[data-toggle="left"]') as HTMLElement
    expect(toggle().style.width).toBe('24px')
    expect(toggle().getAttribute('data-in')).toBeNull()
    key('KeyT', { alt: true })
    expect(frame().getAttribute('data-folded')).toBe('true')
    expect(toggle().getAttribute('data-in')).toBe('strip')
    expect(toggle().style.width).toBe('12px')
    fireEvent.click(toggle())
    expect(screen.getByRole('complementary', { name: 'Left sidebar' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold the title row (alt+T)' }))
    expect(frame().getAttribute('data-folded')).toBeNull()
    expect(toggle().style.width).toBe('24px')
  })

  it('without the groups route the tab menu offers no group; with it, a new coloured group from a tab', async () => {
    const a = row({ label: 'calendar-overlap' })
    world = { sessions: [a], groups: null }
    const one = page()
    fireEvent.contextMenu((await screen.findAllByRole('tab'))[0]!)
    expect(screen.queryByRole('menuitem', { name: /New group/ })).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Detach into its own window' })).toBeTruthy()
    one.unmount()

    world = { sessions: [a], groups: [] }
    page()
    await screen.findAllByRole('tab')
    await waitFor(() => { fireEvent.contextMenu(screen.getAllByRole('tab')[0]!); expect(screen.getByRole('menuitem', { name: /New group/ })).toBeTruthy() })
    fireEvent.click(screen.getByRole('menuitem', { name: /New group/ }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Group name' }), { target: { value: 'Release week' } })
    fireEvent.click(screen.getByRole('radio', { name: 'Colour 6' }))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Make the group' })) })
    await waitFor(() => expect(posts.find(([p]) => p === `/api/terminal/sessions/${a.id}/group`)).toBeTruthy())
    expect(posts.find(([p]) => p === '/api/terminal/groups')![1]).toMatchObject({ name: 'Release week', color: 6, project: 'harbor' })
    expect(posts.find(([p]) => p === `/api/terminal/sessions/${a.id}/group`)![1]).toMatchObject({ group: 'g9' })
    expect(await screen.findByRole('group', { name: 'Release week' })).toBeTruthy()
    expect(localStorage.getItem('sp-aqua-workspace')).not.toBe('g:g9')
  })

  it('collapses a tab group in its project, remembers it on reload and keeps its terminal active', async () => {
    const a = row({ label: 'first' })
    const b = row({ label: 'middle' })
    const c = row({ label: 'last', group: 'g9', state: 'waiting' })
    world = { sessions: [a, b, c], groups: [
      { id: 'g9', name: 'Release', color: 6, project: 'harbor' },
      { id: 'g10', name: 'Other project', color: 2, project: 'kelp' },
    ] }
    const one = page('?ws=harbor')
    const strip = await screen.findByRole('tablist', { name: 'Chats' })
    const group = await within(strip).findByRole('group', { name: 'Release' })
    const tab = await within(strip).findByRole('tab', { name: /first/ })
    fireEvent.contextMenu(tab)
    expect(screen.queryByRole('menuitem', { name: /Other project/ })).toBeNull()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Add to tab group Release' }))
    await waitFor(() => expect(within(strip).getAllByRole('tab').map((el) => el.textContent)).toEqual(['first', 'last', 'middle']))
    fireEvent.click(within(group).getByRole('tab', { name: /last/ }))
    fireEvent.click(within(group).getByRole('button', { name: 'Release' }))
    expect(within(group).queryAllByRole('tab')).toHaveLength(0)
    expect(within(group).getByRole('button', { name: 'Release' }).getAttribute('aria-current')).toBe('true')
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(c.id)
    one.unmount()

    page('?ws=harbor')
    const restored = await screen.findByRole('button', { name: 'Release' })
    expect(restored.getAttribute('aria-expanded')).toBe('false')
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(c.id))
    fireEvent.click(restored)
    fireEvent.contextMenu(screen.getByRole('tab', { name: /first/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove from tab group' }))
    await waitFor(() => expect(within(screen.getByRole('group', { name: 'Release' })).getAllByRole('tab')).toHaveLength(1))
  })

  it('resumes the remembered agent from the tab and shows its verified result there', async () => {
    const tab = row({ remembered_agent: 'cc-known', state: 'shell', program: 'sh' })
    world = { sessions: [tab] }
    page()
    fireEvent.click(await screen.findByRole('button', { name: 'Resume cc-known' }))
    expect(await screen.findByText('Waiting for folder trust')).toBeTruthy()
    expect(posts).toContainEqual([`/api/terminal/sessions/${tab.id}/resume-agent`, { actor: 'operator', agent: 'cc-known' }])
  })

  it('keeps the running terminal clear of inactive Resume controls', async () => {
    const tab = row({ remembered_agent: 'cc-known', state: 'working', program: 'python3' })
    world = { sessions: [tab] }
    page()
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(tab.id))
    expect(screen.queryByRole('button', { name: 'Resume cc-known' })).toBeNull()
  })

  it('explains why verified resume is unavailable on a plain tab', async () => {
    world = { sessions: [row({ remembered_agent: 'cc-known', state: 'shell', program: 'sh', backend: 'plain' })] }
    page()
    const resume = await screen.findByRole('button', { name: 'Resume cc-known' }) as HTMLButtonElement
    expect(resume.disabled).toBe(true)
    expect(screen.getByText('Verified resume requires tmux.')).toBeTruthy()
  })

  it('shows that a chat moved to another tab and jumps there instead of offering Resume', async () => {
    const target = row({ label: 'Resumed Tab', agent_id: 'cc-moved', remembered_agent: 'cc-moved', state: 'waiting', program: 'claude' })
    const oldTab = row({ label: 'Old Tab', agent_id: '', state: 'shell', program: 'bash', moved_agent: 'cc-moved', moved_to: target.id, moved_to_label: 'Resumed Tab' })
    world = { sessions: [oldTab, target] }
    page()
    fireEvent.click(await screen.findByRole('tab', { name: /Old Tab/ }))
    expect(await screen.findByText('Chat cc-moved moved to Resumed Tab')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Resume cc-moved' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Open tab' }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(target.id))
  })

  it('offers Restore all after a restart and shows each chat\'s result, failures with their reason', async () => {
    world = { sessions: [row({})], restore: { needed: 2, sessions: [{ id: 'r1', label: 'release-notes' }, { id: 'r2', label: 'api-limits' }] } }
    page()
    const run = await screen.findByRole('button', { name: 'Restore all' })
    await act(async () => { fireEvent.click(run) })
    expect(await screen.findByText(/the session id is gone/)).toBeTruthy()
    expect(screen.getByText(/waiting for a trust decision/)).toBeTruthy()
    expect(screen.queryByText('Restored')).toBeNull()
    expect(screen.getByRole('button', { name: 'Restore all' })).toBeTruthy()
  })

  it('shows the service states after boot and keeps them available after closing Restore all', async () => {
    world = {
      sessions: [row({})], restore: { needed: 1, sessions: [{ id: 'dev', label: 'dev-server' }] },
      services: [
        { id: 'codex-app-server', label: 'Codex app-server', kind: 'codex', state: 'down', reason: 'socket_missing', terminal_fallback: true },
        { id: 'dev', label: 'dev-server', kind: 'server', state: 'down', reason: 'terminal_lost' },
        { id: 'running', label: 'another service', kind: 'server', state: 'up', reason: 'process_running' },
      ],
    }
    page()
    const restore = (await screen.findByRole('button', { name: 'Restore all' })).closest<HTMLElement>('[role="status"]')!
    expect(await within(restore).findByText('Codex app-server')).toBeVisible()
    expect(within(restore).getByText('The control socket is missing.')).toBeVisible()
    expect(within(restore).getByText('Delivery tries the terminal when a live tab is available.')).toBeVisible()
    expect(within(restore).getByText('The terminal was lost. Restore all can restart it.')).toBeVisible()
    expect(within(restore).getByText('The process is running in its tab.')).toBeVisible()

    fireEvent.click(within(restore).getByRole('button', { name: 'Close' }))
    // Services stands on the left of the title row: after Window settings, before the resource meter.
    const services = screen.getByRole('button', { name: 'Services' })
    expect(services.closest('[data-window-actions]')).toBeNull()
    const left = services.closest('[data-window-title-grid] > *')!
    expect(left).toBe(services.closest('[data-window-title-grid]')!.firstElementChild)
    expect(Array.from(left.querySelectorAll('button'), (b) => b.getAttribute('aria-label')?.split(/ · |, /)[0])).toEqual(['Window settings', 'Services', 'Clock', 'Auto'])
    fireEvent.click(services)
    const card = screen.getByRole('group', { name: 'Services' })
    expect(within(card).getByText('Codex app-server')).toBeVisible()
    // The card hangs under its own button, as the clock's card does.
    expect(card.parentElement).toBe(services.parentElement)
    expect(card.className).toMatch(/top-full left-0/)
    // Escape closes it and gives the focus back to the button.
    within(card).getByText('Codex app-server').closest('li')!.setAttribute('tabindex', '-1')
    ;(within(card).getByText('Codex app-server').closest('li') as HTMLElement).focus()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Services' })).toBeNull()
    expect(document.activeElement).toBe(services)
    // A click outside closes it.
    fireEvent.click(services)
    expect(screen.getByRole('group', { name: 'Services' })).toBeTruthy()
    fireEvent.mouseDown(screen.getByTestId('screen'))
    expect(screen.queryByRole('group', { name: 'Services' })).toBeNull()
  })

  it('opens one card of the title row at a time: Services, the clock, the time square', async () => {
    world = { sessions: [row({})], services: [{ id: 'dev', label: 'dev-server', kind: 'server', state: 'up', reason: 'process_running' }],
      time: { running: [], project: { harbor: 80 }, total: 185, perProject: { harbor: { today: 80, week: 80 } } } }
    page()
    const services = await screen.findByRole('button', { name: 'Services' })
    fireEvent.click(services)
    expect(screen.getByRole('group', { name: 'Services' })).toBeTruthy()
    // The clock opens on the keyboard's focus too: Services closes.
    fireEvent.focus(screen.getByRole('button', { name: /^Clock · / }))
    expect(screen.getByRole('group', { name: 'Clock' })).toBeTruthy()
    expect(screen.queryByRole('group', { name: 'Services' })).toBeNull()
    fireEvent.mouseEnter(await screen.findByRole('button', { name: /^Total today/ }))
    expect(screen.getByRole('group', { name: 'Time by project' })).toBeTruthy()
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()
    fireEvent.click(services)
    expect(screen.getByRole('group', { name: 'Services' })).toBeTruthy()
    expect(screen.queryByRole('group', { name: 'Time by project' })).toBeNull()
  })

  it('puts Services before the resource meter and the clock after it', async () => {
    world = { sessions: [row({})], services: [{ id: 'dev', label: 'dev-server', kind: 'server', state: 'up', reason: 'process_running' }] }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    qc.setQueryData(['monitor', 'now'], { enabled: true, sample: { cpu: 10 }, spark: [] })
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={['/term']}><TermApp /></MemoryRouter></QueryClientProvider>)
    const services = await screen.findByRole('button', { name: 'Services' })
    const left = services.closest('[data-window-title-grid] > *')!
    // In the order Tab reaches them.
    const labels = Array.from(left.querySelectorAll('button'), (b) => b.getAttribute('aria-label'))
    expect(labels.slice(0, 3)).toEqual(['Window settings', 'Services', 'System resources'])
    // The clock square follows the resource meter.
    expect(labels[3]).toMatch(/^Clock · \d\d:\d\d · /)
  })

  it('keeps the restore offer visible when the request fails', async () => {
    world = { sessions: [row({})], restoreFailure: true,
      restore: { needed: 1, sessions: [{ id: 'r1', label: 'release-notes' }] } }
    page()
    const run = await screen.findByRole('button', { name: 'Restore all' })
    await act(async () => { fireEvent.click(run) })
    const offer = screen.getByRole('status')
    expect(within(offer).getByText('Restore did not run')).toBeTruthy()
    expect(within(offer).getByRole('button', { name: 'Restore all' })).toBeTruthy()
    expect(within(offer).getByText('release-notes')).toBeTruthy()
    expect(within(offer).queryByText('Restored')).toBeNull()
  })

  it('a detached chat window: that one chat, no strip, its workspace named in the title', async () => {
    const a = row({ label: 'calendar-overlap' })
    world = { sessions: [a, row({ label: 'api-limits' })] }
    page(`?detached=${a.id}`)
    expect(await screen.findByRole('dialog', { name: 'Window: calendar-overlap — from harbor' })).toBeTruthy()
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a.id))
    expect(screen.queryByRole('tablist', { name: 'Chats' })).toBeNull()
  })

  it('a workspace window shows that workspace and nothing folded', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' }), row({ project: 'kelp', label: 'release-0.9' })] }
    page('?ws=kelp')
    const tabs = await screen.findByRole('tablist', { name: 'Chats' })
    await waitFor(() => expect(within(tabs).getAllByRole('tab').map((x) => x.textContent)).toEqual(['release-0.9']))
    expect(screen.queryByRole('button', { name: /\+1/ })).toBeNull()
  })

  it('changes the fullscreen control when the native window enters and leaves fullscreen', async () => {
    world = { sessions: [row({ label: 'api-limits' })] }
    const sent: unknown[] = []
    let receive: ((value: boolean) => void) | undefined
    ;(window as unknown as { spWindow: unknown }).spWindow = {
      postMessage: (message: unknown) => sent.push(message),
      observeFullscreen: (listener: (value: boolean) => void) => { receive = listener; return () => { receive = undefined } },
    }
    page()
    const enter = await screen.findByRole('button', { name: 'Enter fullscreen' })
    const enterIcon = enter.querySelector('svg')?.innerHTML
    expect(enterIcon).toBeTruthy()
    fireEvent.click(enter)
    expect(sent).toContainEqual({ op: 'fullscreen' })
    expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBe(enter)
    act(() => receive?.(true))
    const exit = screen.getByRole('button', { name: 'Exit fullscreen' })
    expect(exit.querySelector('svg')?.innerHTML).not.toBe(enterIcon)
    act(() => receive?.(false))
    expect(screen.getByRole('button', { name: 'Enter fullscreen' }).querySelector('svg')?.innerHTML).toBe(enterIcon)
  })

  it('draws the time square after the clock: the day total over the project time, with the timer state for screen readers', async () => {
    world = { sessions: [row({ label: 'api-limits' })], services: [{ id: 'dev', label: 'dev-server', kind: 'server', state: 'up', reason: 'process_running' }],
      time: { running: [], project: { harbor: 80 }, total: 185, working: ['harbor'] } }
    page()
    const square = await screen.findByRole('button', { name: 'Total today 3:05, harbor 1:20, counting' })
    const left = square.closest('[data-window-title-grid] > *')!
    expect(left).toBe(square.closest('[data-window-title-grid]')!.firstElementChild)
    const labels = Array.from(left.querySelectorAll('button'), (b) => b.getAttribute('aria-label')?.split(/ · |, /)[0])
    // Then the session timer's square: the right end holds no timers.
    expect(labels).toEqual(['Window settings', 'Services', 'Clock', 'Total today 3:05', 'Auto'])
    expect(square.querySelector('[data-square-top]')?.textContent).toBe('Σ 3:05')
    expect(square.querySelector('[data-square-small]')?.textContent).toBe('1:20')
    expect(square.querySelector('[data-project-timer-dot]')).toBeTruthy()
    expect(square.dataset.timer).toBe('counting')
    expect(square.title).toMatch(/Total timer: My work time · Project timer: My work time/)
    // The right group holds no time chips any more.
    expect(document.querySelector('[data-window-actions] [data-timer-kind]')).toBeNull()
  })

  it('opens the time by project from the square, and the Timer page from the card', async () => {
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 80 }, total: 185,
      perProject: { harbor: { today: 80, week: 200 }, kelp: { today: 60, week: 60 }, lumen: { today: 30, week: 90 }, moss: { today: 10, week: 10 }, reed: { today: 5, week: 5 }, dust: { today: 0, week: 0 } } } }
    const sent: unknown[] = []
    ;(window as unknown as { spWindow: unknown }).spWindow = { postMessage: (m: unknown) => sent.push(m) }
    page()
    fireEvent.mouseEnter(await screen.findByRole('button', { name: /^Total today 3:05/ }))
    expect(sent).not.toContainEqual({ op: 'open', url: `${window.location.origin}/time` })
    const card = screen.getByRole('group', { name: 'Time by project' })
    const rows = Array.from(card.querySelectorAll('[data-timer-card-row]'), (r) => Array.from(r.children, (c) => c.textContent))
    expect(rows[0]).toEqual(['harbor', '1:20', '3:20'])
    // A project of a few seconds, 0:00 in both columns, is left out.
    expect(rows).toHaveLength(5)
    fireEvent.click(within(card).getByRole('button', { name: 'Open the Timer page' }))
    expect(sent).toContainEqual({ op: 'open', url: `${window.location.origin}/time` })
  })

  it("shows the session's time in the time card as a value, not a second live slot", async () => {
    localStorage.setItem('sp-term-health', JSON.stringify({ on: true }))
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 80 }, total: 185, perProject: { harbor: { today: 80, week: 80 } } } }
    page()
    fireEvent.mouseEnter(await screen.findByRole('button', { name: /^Total today/ }))
    const card = screen.getByRole('group', { name: 'Time by project' })
    expect(card.querySelector('[data-health-title], [data-timer-modes]')).toBeNull()
    expect(card.querySelector('[data-timer-card-session]')?.textContent).toMatch(/^Time without a break\d+:\d\d$/)
  })

  it('gives the focus back from the time card: to its square on Escape, to the terminal after a click on nothing', async () => {
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 80 }, total: 185, perProject: { harbor: { today: 80, week: 80 } } } }
    page()
    const total = await screen.findByRole('button', { name: /^Total today/ })
    fireEvent.mouseEnter(total)
    act(() => within(screen.getByRole('group', { name: 'Time by project' })).getByRole('button', { name: 'Open the Timer page' }).focus())
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Time by project' })).toBeNull()
    expect(document.activeElement).toBe(total)

    fireEvent.mouseEnter(total)
    const inside = within(screen.getByRole('group', { name: 'Time by project' })).getByRole('button', { name: 'Open the Timer page' })
    act(() => inside.focus())
    fireEvent.mouseDown(document.querySelector('[data-window-name]')!)
    act(() => inside.blur())
    expect(screen.queryByRole('group', { name: 'Time by project' })).toBeNull()
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('xterm-input')))
  })

  it('closes every title-row card on Escape with the focus left in the terminal, and the terminal never gets the key', async () => {
    localStorage.setItem('sp-term-health', JSON.stringify({ on: true }))
    world = { sessions: [row({ label: 'api-limits' })], services: [{ id: 'dev', label: 'dev-server', kind: 'server', state: 'up', reason: 'process_running' }],
      time: { running: [], project: { harbor: 80 }, total: 185, perProject: { harbor: { today: 80, week: 80 } } } }
    page()
    const terminal = await screen.findByTestId('xterm-input')
    const keys: string[] = []
    terminal.addEventListener('keydown', (event) => keys.push(event.key))
    const opens: Array<[string, () => void]> = [
      ['Services', () => fireEvent.click(screen.getByRole('button', { name: 'Services' }))],
      ['Clock', () => fireEvent.mouseEnter(screen.getByRole('button', { name: /^Clock · / }))],
      ['Time by project', () => fireEvent.mouseEnter(screen.getByRole('button', { name: /^Total today/ }))],
    ]
    const modes = document.querySelector<HTMLElement>('[data-timer-modes-switch]')
    if (modes) opens.push(['Title-row timer', () => fireEvent.click(modes)])
    await screen.findByRole('button', { name: /^Total today/ })
    for (const [name, open] of opens) {
      act(() => terminal.focus())
      open()
      expect(screen.getByRole('group', { name })).toBeTruthy()
      expect(document.activeElement).toBe(terminal)
      fireEvent.keyDown(terminal, { key: 'Escape' })
      expect(screen.queryByRole('group', { name }), `${name} closes`).toBeNull()
      fireEvent.mouseLeave(document.querySelector('[data-window-title-grid]')!.firstElementChild!)
    }
    expect(keys, 'no Escape reached the terminal').toEqual([])
    // With no card open, Escape is the terminal's.
    fireEvent.keyDown(terminal, { key: 'Escape' })
    expect(keys).toEqual(['Escape'])
  })

  it('opens the resources panel over the terminal from the meter\'s click; Escape closes it to the meter and never reaches the terminal', async () => {
    world = { sessions: [row({ label: 'api-limits' })] }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    qc.setQueryData(['monitor', 'now'], { enabled: true, sample: { cpu: 10, load1: 0.5 }, spark: [] })
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={['/term']}><TermApp /></MemoryRouter></QueryClientProvider>)
    const terminal = await screen.findByTestId('xterm-input')
    const keys: string[] = []
    terminal.addEventListener('keydown', (event) => keys.push(event.key))
    const meter = screen.getByRole('button', { name: 'System resources' })
    expect(qc.getQueryCache().findAll({ queryKey: ['monitor', 'series'] })).toEqual([])
    act(() => meter.focus())
    fireEvent.click(meter)
    const sheet = screen.getByRole('dialog', { name: 'System resources' })
    expect(meter).toHaveAttribute('aria-expanded', 'true')
    expect(await within(sheet).findByText('load 0.50')).toBeTruthy()
    // The terminal runs on behind it, out of the keyboard's reach.
    expect(terminal.closest('[inert]')).toBeTruthy()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    fireEvent.keyDown(terminal, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: 'System resources' })).toBeNull()
    expect(document.activeElement).toBe(meter)
    expect(terminal.closest('[inert]')).toBeNull()
    expect(keys.filter((k) => k === 'Escape'), 'only the Escape sent after the close').toEqual(['Escape'])
    expect(qc.getQueryCache().find({ queryKey: ['monitor', 'series', '1h'] })?.getObserversCount() ?? 0).toBe(0)
  })

  it('opens the clock\'s panel, named for the calendar and the zones it holds, from the clock\'s click', async () => {
    world = { sessions: [row({ label: 'api-limits' })] }
    // The month measures its width (jsdom has no layout, nor the observer).
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    page()
    await screen.findByTestId('xterm-input')
    fireEvent.click(screen.getByRole('button', { name: /^Clock · / }))
    const sheet = screen.getByRole('dialog', { name: 'Calendar and time zones' })
    expect(await within(sheet).findByRole('region', { name: 'Time zones' })).toBeTruthy()
    fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog', { name: 'Calendar and time zones' })).toBeNull()
  })

  it('opens the time panel from the time square\'s click; hover keeps the card', async () => {
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 80 }, total: 185, perProject: { harbor: { today: 80, week: 80 } } } }
    page()
    const square = await screen.findByRole('button', { name: /^Total today/ })
    fireEvent.mouseEnter(square)
    expect(screen.getByRole('group', { name: 'Time by project' })).toBeTruthy()
    fireEvent.click(square)
    expect(screen.queryByRole('group', { name: 'Time by project' })).toBeNull()
    const sheet = screen.getByRole('dialog', { name: 'Time' })
    expect(square).toHaveAttribute('aria-expanded', 'true')
    expect(await within(sheet).findByRole('region', { name: 'The last 7 days' })).toBeTruthy()
    fireEvent.click(square)
    expect(screen.queryByRole('dialog', { name: 'Time' })).toBeNull()
  })

  it('lists the projects in the time card also when the total timer is off', async () => {
    localStorage.setItem('sp-aqua-window-layout', JSON.stringify({ totalTimer: 'off' }))
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 80 }, total: 185,
      perProject: { harbor: { today: 80, week: 200 }, kelp: { today: 60, week: 60 } } } }
    page()
    const square = await screen.findByRole('button', { name: /^harbor 1:20/ })
    fireEvent.mouseEnter(square)
    const card = screen.getByRole('group', { name: 'Time by project' })
    await waitFor(() => expect(card.querySelectorAll('[data-timer-card-row]')).toHaveLength(2))
    expect(within(card).queryByText('No time in the last 7 days.')).toBeNull()
    expect(within(card).getByText('Σ')).toBeTruthy()
  })

  it('draws no time square when the server has no time routes', async () => {
    world = { sessions: [row({ label: 'api-limits' })] }
    page()
    await screen.findAllByRole('tab')
    expect(document.querySelector('[data-time-square]')).toBeNull()
  })

  it('keeps the clock\'s time zones as a window preference, edited in Window settings or the clock\'s card', async () => {
    world = { sessions: [row({ label: 'api-limits' })] }
    const view = page()
    await screen.findAllByRole('tab')
    fireEvent.click(screen.getByRole('button', { name: 'Window settings' }))
    const settings = screen.getByRole('complementary', { name: 'Window settings' })
    fireEvent.click(within(settings).getByText('Clock'))
    fireEvent.change(within(settings).getByLabelText('Add a time zone'), { target: { value: 'tokyo' } })
    fireEvent.click(within(settings).getByRole('option', { name: /^Tokyo/ }))
    expect(JSON.parse(localStorage.getItem('sp-aqua-window-layout')!).clockZones).toEqual(['Asia/Tokyo'])
    view.unmount()
    page()
    await screen.findAllByRole('tab')
    fireEvent.mouseEnter(screen.getByRole('button', { name: /^Clock · / }))
    const card = screen.getByRole('group', { name: 'Clock' })
    expect(within(card).getByText('Tokyo')).toBeTruthy()
    fireEvent.click(within(card).getByRole('button', { name: 'Remove Tokyo' }))
    expect(JSON.parse(localStorage.getItem('sp-aqua-window-layout')!).clockZones).toEqual([])
  })

  it('lets the timer settings choose what each line of the time square counts; off hides a line, both off the square', async () => {
    localStorage.setItem('sp-aqua-window-layout', JSON.stringify({ timerOrder: ['total', 'session', 'project'], projectFolded: true }))
    world = { sessions: [row({ label: 'api-limits' })], time: { running: [], project: { harbor: 5 }, total: 12, totalAgent: 45 } }
    const view = page()
    // Old stored keys from the chips and the bar are read past without a word.
    await screen.findByRole('button', { name: /^Total today 0:12, harbor 0:05/ })
    fireEvent.click(screen.getByRole('button', { name: 'Window settings' }))
    const settings = screen.getByRole('complementary', { name: 'Window settings' })
    fireEvent.click(within(settings).getByText('Timers'))
    expect(within(settings).queryByRole('button', { name: /^Move / })).toBeNull()
    fireEvent.change(within(settings).getByLabelText('Project timer'), { target: { value: 'off' } })
    fireEvent.change(within(settings).getByLabelText('Total timer'), { target: { value: 'agents' } })
    const agents = await screen.findByRole('button', { name: 'Total today 0:45, timer off' })
    expect(agents.querySelector('[data-square-small]')).toBeNull()
    expect(agents.title).toMatch(/Total timer: Agent work time/)
    view.unmount()
    page()
    expect(await screen.findByRole('button', { name: /^Total today 0:45/ })).toBeTruthy()
    const stored = JSON.parse(localStorage.getItem('sp-aqua-window-layout')!)
    expect(stored).toMatchObject({ projectTimer: 'off', totalTimer: 'agents' })
    expect(stored).not.toHaveProperty('timerOrder')
    expect(stored).not.toHaveProperty('projectFolded')
    fireEvent.click(screen.getByRole('button', { name: 'Window settings' }))
    const again = screen.getByRole('complementary', { name: 'Window settings' })
    fireEvent.click(within(again).getByText('Timers'))
    fireEvent.change(within(again).getByLabelText('Total timer'), { target: { value: 'off' } })
    await waitFor(() => expect(document.querySelector('[data-time-square]')).toBeNull())
  })

  it('shows sleep and wake only when the server knows sleep', async () => {
    const a = row({ label: 'calendar-overlap' })
    world = { sessions: [a] }
    const one = page()
    fireEvent.contextMenu((await screen.findAllByRole('tab'))[0]!)
    expect(screen.queryByRole('menuitem', { name: /Sleep/ })).toBeNull()
    one.unmount()
    world = { sessions: [{ ...a, asleep: false }] }
    page()
    fireEvent.contextMenu((await screen.findAllByRole('tab'))[0]!)
    fireEvent.click(screen.getByRole('menuitem', { name: /Sleep/ }))
    await waitFor(() => expect(posts.find(([p]) => p === `/api/terminal/sessions/${a.id}/sleep`)).toBeTruthy())
  })
})

describe('the tab strip', () => {
  const chat = (p: Record<string, unknown> = {}) => ({ name: '', tool: 'claude-code', tasks_done: 0, tasks_all: 0, branches: 0, ctx_pct: null, ctx_size: null, ctx_at: '', ...p })
  const tabTexts = () => within(screen.getByRole('tablist', { name: 'Chats' })).getAllByRole('tab').map((x) => x.querySelector('[data-tab-title]')?.textContent ?? x.textContent)

  it('a tab is titled with the chat\'s own name: the program\'s title, else the chat\'s name, never the project', async () => {
    const a = row({ label: 'claude' })
    const b = row({ label: 'harbor', kind: 'shell' })
    const c = row({ label: 'claude' })
    world = { sessions: [a, b, c], tabs: {
      [a.id]: { title: 'hbr-2611-17', agent_id: 'cc-a', chat: chat({ name: 'Booking emails' }) },
      [b.id]: { title: '', agent_id: '', chat: null },
      [c.id]: { title: '', agent_id: 'cc-c', chat: chat({ name: 'Pricing page copy' }) },
    } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr-2611-17', 'harbor', 'Pricing page copy']))
  })

  it('the title the program sets in the terminal in front (OSC) shows at once; the operator\'s rename wins over it', async () => {
    const a = row({ label: 'claude' })
    world = { sessions: [a], tabs: { [a.id]: { title: '', agent_id: 'cc-a', chat: chat({ name: 'from SP' }) } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['from SP']))
    fireEvent.click(screen.getByTestId('osc'))
    await waitFor(() => expect(tabTexts()).toEqual(['hbr-2611-18']))
    // double click: rename in place; Enter saves and marks the name as the operator's
    fireEvent.doubleClick(within(screen.getByRole('tablist', { name: 'Chats' })).getAllByRole('tab')[0]!)
    const input = screen.getByRole('textbox', { name: 'Name' }) as HTMLInputElement
    fireEvent.change(input, { target: { value: 'my name' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(posts.find(([p, b]) => p === `/api/terminal/sessions/${a.id}/rename` && (b as { label: string }).label === 'my name')).toBeTruthy())
    expect(JSON.parse(localStorage.getItem('sp-term-named') ?? '[]')).toContain(a.id)
  })

  it('keeps automatic titles through a refused rename and honours the next confirmed rename', async () => {
    const a = row({ label: 'harbor' })
    const pending: Array<(ok: boolean) => void> = []
    let finishRead!: () => void
    world = { sessions: [a], tabs: { [a.id]: { title: 'Live title', agent_id: '', chat: null } },
      rename: (label) => new Promise<Response>((resolve) => {
        pending.push((ok) => {
          if (ok) {
            world.sessions = [{ ...a, label }]
            world.readSessions = () => new Promise<Response>((resume) => {
              finishRead = () => resume(Response.json({ sessions: world.sessions, counts: {} }))
            })
          }
          resolve(Response.json(ok ? { session: world.sessions[0] } : { detail: 'rename refused' }, { status: ok ? 200 : 409 }))
        })
      }) }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['Live title']))
    const tab = screen.getByRole('tab', { name: /Live title/ })
    fireEvent.doubleClick(tab)
    const input = screen.getByRole('textbox', { name: 'Name' })
    fireEvent.change(input, { target: { value: 'Rejected name' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(pending).toHaveLength(1))
    expect(tabTexts()).toEqual(['Live title'])
    fireEvent.contextMenu(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab'))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename…' }))
    const menuInput = screen.getByRole('textbox', { name: 'Name' })
    fireEvent.change(menuInput, { target: { value: 'Saved name' } })
    fireEvent.submit(menuInput.closest('form')!)
    await waitFor(() => expect(pending).toHaveLength(2))
    await act(async () => pending[0]!(false))
    expect(tabTexts()).toEqual(['Live title'])
    expect(JSON.parse(localStorage.getItem('sp-term-named') ?? '[]')).not.toContain(a.id)
    await act(async () => pending[1]!(true))
    await waitFor(() => expect(tabTexts()).toEqual(['Saved name']))
    expect(JSON.parse(localStorage.getItem('sp-term-named') ?? '[]')).toEqual([a.id])
    await waitFor(() => expect(finishRead).toBeTypeOf('function'))
    await act(async () => finishRead())
  })

  it('held Alt shows each tab\'s facts and a ×; releasing Alt or leaving the window brings the tabs back', async () => {
    const a = row({ label: 'claude', state: 'waiting', last_output: Date.now() / 1000 - 12 * 60 })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat({ tasks_done: 1, tasks_all: 2, branches: 3 }) } } }
    const { container } = page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr']))
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    fireEvent.keyDown(window, { key: 'Alt', code: 'AltLeft', altKey: true })
    const facts = await waitFor(() => { const el = container.querySelector('[data-alt="b"]'); expect(el).toBeTruthy(); return el! })
    expect(facts.textContent).toContain('1/2')
    expect(facts.textContent).toContain('3')
    expect(facts.textContent).toMatch(/12 min/)
    expect(screen.getByRole('button', { name: 'Close the tab hbr' })).toBeTruthy()
    fireEvent.keyUp(window, { key: 'Alt', code: 'AltLeft' })
    await waitFor(() => expect(container.querySelector('[data-alt="b"]')).toBeNull())
    fireEvent.keyDown(window, { key: 'Alt', code: 'AltLeft', altKey: true })
    await waitFor(() => expect(container.querySelector('[data-alt="b"]')).toBeTruthy())
    fireEvent.blur(window)
    await waitFor(() => expect(container.querySelector('[data-alt="b"]')).toBeNull())
  })

  it('the strip over each tab draws dots: closed tasks, context, waiting (tab state «dots»)', async () => {
    localStorage.setItem('sp-term-tabstate', 'dots')
    const a = row({ label: 'claude' })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat({ tasks_done: 2, tasks_all: 2, ctx_pct: 90 }) } } }
    const { container } = page()
    await waitFor(() => expect(container.querySelector('[data-strip="c"] [data-part="closed"]')?.getAttribute('data-dots')).toBe('5'))
    expect(container.querySelector('[data-part="context"]')?.getAttribute('data-dots')).toBe('5')
    expect(container.querySelector('[data-part="waiting"]')?.getAttribute('data-dots')).toBe('0')
  })

  it('by default each tab draws six dots, the chat\'s last six hours; a waiting chat warms them', async () => {
    const hour = (h: number, msgs: number) => ({ start: `2026-11-18T${h}:00:00`, end: `2026-11-18T${h + 1}:00:00`, msgs, commits: 0, tasks: 0, tokens: 0 })
    const rhythm = { period_min: 60, periods: [11, 12, 13, 14, 15, 16].map((h, i) => hour(h, i * 6)) }
    const a = row({ label: 'claude' })
    const b = row({ label: 'claude', state: 'waiting', last_output: Date.now() / 1000 - 25 * 60 })
    world = { sessions: [a, b], tabs: {
      [a.id]: { title: 'busy', agent_id: 'cc-a', chat: chat({ rhythm }) },
      [b.id]: { title: 'waits', agent_id: 'cc-b', chat: chat({ rhythm }) },
    } }
    const { container } = page()
    const dotsOf = (sid: string) => [...container.querySelectorAll(`[data-tab="${sid}"] [data-tabstate="rhythm"] [data-dot]`)]
    await waitFor(() => expect(dotsOf(a.id).map((d) => d.getAttribute('data-v'))).toEqual(['0.00', '0.20', '0.40', '0.60', '0.80', '1.00']))
    expect(container.querySelector('[data-strip="c"]')).toBeNull()
    expect(container.querySelector(`[data-tab="${a.id}"] [data-tabstate="rhythm"]`)?.getAttribute('data-warm')).toBe('0.00')
    expect(container.querySelector(`[data-tab="${b.id}"] [data-tabstate="rhythm"]`)?.getAttribute('data-warm')).toBe('2.00')
    expect(container.querySelector(`[data-tab="${a.id}"] [data-tabstate="rhythm"]`)?.getAttribute('title')).toContain('16:00–17:00 · 30 messages')
  })

  it('"+": a plain click opens a plain shell in the project; Ctrl+click opens the list, 1–9 pick, Esc closes', async () => {
    const a = row({ label: 'claude', program: 'codex' })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat({ tool: 'codex' }) } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr']))
    const plus = screen.getByRole('button', { name: 'New terminal' })
    fireEvent.click(plus)
    await waitFor(() => expect(posts.filter(([p]) => p === '/api/terminal/sessions')).toHaveLength(1))
    const [, shell] = posts.find(([p]) => p === '/api/terminal/sessions')! as [string, { role: string; project: string; command?: string }]
    expect(shell).toMatchObject({ kind: 'shell', role: 'shell', project: 'harbor' })
    expect(shell.command).toBeUndefined()
    expect(screen.queryByRole('menu', { name: 'Open a new terminal' })).toBeNull()

    fireEvent.click(plus, { ctrlKey: true })
    const menu = screen.getByRole('menu', { name: 'Open a new terminal' })
    expect(within(menu).getByRole('menuitem', { name: /New chat in its own worktree/ }).hasAttribute('disabled')).toBe(true)
    // the installed agents only (the stub: Claude Code and Codex)
    await waitFor(() => expect(within(menu).getAllByRole('menuitem').map((x) => x.getAttribute('data-item')).filter(Boolean))
      .toEqual(['shell', 'agent', 'server', 'branch', 'resume', 'task', 'worktree', 'tidy']))
    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu', { name: 'Open a new terminal' })).toBeNull())

    fireEvent.contextMenu(plus, { ctrlKey: true, button: 2 })
    expect(screen.getByRole('menu', { name: 'Open a new terminal' })).toBeTruthy()
    expect(posts.filter(([p]) => p === '/api/terminal/sessions')).toHaveLength(1)
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(screen.queryByRole('menu', { name: 'Open a new terminal' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    posts.length = 0
    fireEvent.keyDown(window, { key: '3' })
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { role: string }).role === 'server')).toBeTruthy())
    expect(screen.queryByRole('menu', { name: 'Open a new terminal' })).toBeNull()

    // alt+N opens the list; Ctrl+Shift+T opens a shell at once
    key('KeyN', { alt: true })
    expect(screen.getByRole('menu', { name: 'Open a new terminal' })).toBeTruthy()
    fireEvent.keyDown(window, { key: 'Escape' })
    posts.length = 0
    key('KeyT', { ctrl: true, shift: true })
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { role: string }).role === 'shell')).toBeTruthy())
  })

  it('the left sidebar: «New terminal» opens a shell, its "⌄" the same list', async () => {
    const a = row({ label: 'claude' })
    world = { sessions: [a] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    key('BracketLeft', { alt: true })
    const nav = await screen.findByRole('navigation', { name: 'Workspaces' })
    expect(within(nav).queryByRole('button', { name: /^New chat/ })).toBeNull()
    posts.length = 0
    fireEvent.click(within(nav).getByRole('button', { name: 'New terminal' }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { role: string }).role === 'shell' && (b as { project: string }).project === 'harbor')).toBeTruthy())
    fireEvent.click(within(nav).getByRole('button', { name: 'Choose what to open' }))
    const menu = screen.getByRole('menu', { name: 'Open a new terminal' })
    expect(within(menu).getByRole('menuitem', { name: /^Plain terminal/ })).toBeTruthy()
    expect(within(menu).getByRole('menuitem', { name: /^Dev server/ })).toBeTruthy()
  })

  it('every workspace: projects without terminals as quiet tiles, «New terminal» there, and a new workspace', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' })], groups: [] }
    const { container } = page()
    await screen.findByRole('tablist', { name: 'Chats' })
    key('ArrowUp', { ctrl: true, shift: true })
    key('ArrowUp', { ctrl: true, shift: true })
    expect(container.querySelector('[data-level]')?.getAttribute('data-level')).toBe('all')
    const idle = [...container.querySelectorAll('section[data-idle]')].map((x) => x.getAttribute('aria-label'))
    expect(idle).toEqual(['kelp', 'lumen'])
    const kelp = screen.getByRole('region', { name: 'kelp' })
    expect(within(kelp).getByText('no terminals')).toBeTruthy()
    posts.length = 0
    fireEvent.click(within(kelp).getByRole('button', { name: 'New terminal' }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { role: string }).role === 'shell' && (b as { project: string }).project === 'kelp')).toBeTruthy())
    // a click on the name opens the empty workspace
    fireEvent.click(within(screen.getByRole('region', { name: 'lumen' })).getByRole('button', { name: /lumen/ }))
    await waitFor(() => expect(container.querySelector('[data-level]')?.getAttribute('data-level')).toBe('chat'))
    expect(screen.getByText('No terminal in this workspace.')).toBeTruthy()
    // a new workspace, named on its tile
    key('ArrowUp', { ctrl: true, shift: true }); key('ArrowUp', { ctrl: true, shift: true })
    const tile = screen.getByRole('region', { name: 'New workspace' })
    fireEvent.click(within(tile).getByRole('button', { name: /New workspace/ }))
    fireEvent.change(within(tile).getByRole('textbox', { name: 'Group name' }), { target: { value: 'Launch' } })
    fireEvent.click(within(tile).getByRole('button', { name: 'Make the workspace' }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/groups' && (b as { name: string }).name === 'Launch')).toBeTruthy())
  })

  it('the list branches the chat and starts one from a board task', async () => {
    const a = row({ label: 'claude' })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat() } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr']))
    const open = () => fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    open()
    posts.length = 0
    fireEvent.click(screen.getByRole('menuitem', { name: /^Branch the current chat/ }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { command: string }).command.includes('--fork-session'))).toBeTruthy())
    open()
    fireEvent.click(screen.getByRole('menuitem', { name: /^New chat from a board task/ }))
    expect(screen.queryByRole('menuitem', { name: /tk_2/ })).toBeNull()
    fireEvent.click(await screen.findByRole('menuitem', { name: /tk_1 · Fix the bill/ }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { kind: string; task_id: string }).kind === 'start' && (b as { task_id: string }).task_id === 'tk_1')).toBeTruthy())
  })

  it('«New chat…» opens a tab with a choice of agent; picking one starts it as before and the tab goes', async () => {
    const a = row({ label: 'claude' })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat() } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr']))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^New chat…/ }))
    const strip = screen.getByRole('tablist', { name: 'Chats' })
    expect(within(strip).getByRole('tab', { name: /New chat/ }).getAttribute('aria-selected')).toBe('true')
    expect(within(strip).getByRole('tab', { name: /hbr/ }).getAttribute('aria-selected')).toBe('false')
    const picker = screen.getByRole('region', { name: 'New chat' })
    // the installed agents only (the stub: Claude Code and Codex)
    await waitFor(() => expect([...picker.querySelectorAll('[data-start]')].map((x) => x.getAttribute('data-start'))).toEqual(['agent:claude', 'agent:codex']))
    posts.length = 0
    fireEvent.click(within(picker).getByRole('button', { name: /^Codex/ }))
    await waitFor(() => expect(posts.find(([p, b]) => p === '/api/terminal/sessions' && (b as { command: string; role: string }).command === 'codex' && (b as { role: string }).role === 'chat')).toBeTruthy())
    expect(screen.queryByRole('region', { name: 'New chat' })).toBeNull()
    expect(within(strip).queryByRole('tab', { name: /New chat/ })).toBeNull()
  })

  it('«Resume…» opens the Agents tab: a running chat goes to its tab, another resumes through the confirm', async () => {
    const a = row({ label: 'claude', agent_id: 'cc-a' })
    const b = row({ label: 'shell' })
    world = { sessions: [a, b], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat() }, [b.id]: { title: 'sh', agent_id: '', chat: null } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr', 'sh']))
    fireEvent.click(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /sh/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Resume…/ }))
    const agentsPage = screen.getByRole('region', { name: 'Agents' })
    await waitFor(() => expect(agentsPage.querySelector('tr[data-agent="cc-a"]')).toBeTruthy())
    const runningRow = agentsPage.querySelector('tr[data-agent="cc-a"]') as HTMLElement
    fireEvent.click(within(runningRow).getByRole('button', { name: /open in tab hbr/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a.id))
    expect(screen.queryByRole('region', { name: 'Agents' })).toBeNull()
    // The Agents tab stays in the strip; back to it, and resume the closed chat.
    fireEvent.click(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /Agents/ }))
    const oldRow = screen.getByRole('region', { name: 'Agents' }).querySelector('tr[data-agent="cc-old"]') as HTMLElement
    fireEvent.click(within(oldRow).getByRole('button', { name: /Resume/ }))
    expect(await screen.findByRole('dialog', { name: 'Resume agent terminal' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    // Closing the tab shows the terminal again.
    fireEvent.click(screen.getByRole('button', { name: 'Close the tab Agents' }))
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).queryByRole('tab', { name: /Agents/ })).toBeNull()
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a.id)
  })

  it('a tab whose agent exited (or whose restore fell back to the shell) does not hold the chat: the Agents tab offers Resume and confirms it, never jumping to that shell', async () => {
    const a = row({ label: 'claude', agent_id: 'cc-old', state: 'shell', program: 'bash' })
    const b = row({ label: 'other' })
    world = { sessions: [a, b], tabs: { [a.id]: { title: 'bash tab', agent_id: 'cc-old', chat: chat() }, [b.id]: { title: 'other', agent_id: '', chat: null } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['bash tab', 'other']))
    fireEvent.click(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /other/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Resume…/ }))
    const agentsPage = screen.getByRole('region', { name: 'Agents' })
    await waitFor(() => expect(agentsPage.querySelector('tr[data-agent="cc-old"]')).toBeTruthy())
    const oldRow = agentsPage.querySelector('tr[data-agent="cc-old"]') as HTMLElement
    expect(within(oldRow).queryByRole('button', { name: /open in tab/ })).toBeNull()
    fireEvent.click(within(oldRow).getByRole('button', { name: /Resume/ }))
    expect(await screen.findByRole('dialog', { name: 'Resume agent terminal' })).toBeTruthy()
    // Still on the Agents page, not sent to the bash tab.
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /bash tab/ }).getAttribute('aria-selected')).toBe('false')
  })

  it('resolves the chat from fresh terminal state and ignores an associated service', async () => {
    const old = row({ agent_id: 'cc-old' })
    const current = row({ agent_id: 'cc-old' })
    const service = row({ role: 'server', state: 'running', agent_id: 'cc-old' })
    world = {
      sessions: [old], actionSessions: [service, current],
      tabs: { [old.id]: { title: 'old', agent_id: 'cc-old', chat: chat() } },
    }

    expect((await readAgentTerminals('cc-old')).map((session) => session.id)).toEqual([current.id])
  })

  it('with a chat in two tabs, the running one is the one to go to, not a newer sleeping one', async () => {
    const run = row({ label: 'claude', agent_id: 'cc-old', created: '2026-11-16T09:00' })
    const nap = row({ label: 'claude', agent_id: 'cc-old', asleep: true, state: 'asleep', created: '2026-11-16T11:00', woken_at: '2026-11-16T11:00' })
    world = { sessions: [run, nap], tabs: { [run.id]: { title: 'awake', agent_id: 'cc-old', chat: chat() }, [nap.id]: { title: 'napping', agent_id: 'cc-old', chat: chat() } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['awake', 'napping']))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Resume…/ }))
    const agentsPage = screen.getByRole('region', { name: 'Agents' })
    await waitFor(() => expect(agentsPage.querySelector('tr[data-agent="cc-old"]')).toBeTruthy())
    expect(within(agentsPage.querySelector('tr[data-agent="cc-old"]') as HTMLElement).getByRole('button', { name: /open in tab awake/ })).toBeTruthy()
  })

  it('«Close unneeded…» opens a page tab listing the window\'s terminals, ranked, with a close ×; Esc closes it', async () => {
    const a = row({ label: 'claude', agent_id: 'cc-a', state: 'waiting', program: 'claude' })
    const b = row({ label: 'bare', state: 'ended', program: '' })
    world = { sessions: [a, b], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat() }, [b.id]: { title: 'old', agent_id: '', chat: null } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr', 'old']))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Close unneeded…/ }))
    const tidy = screen.getByRole('region', { name: 'Close unneeded' })
    await waitFor(() => expect([...tidy.querySelectorAll('tr[data-close]')].map((x) => x.getAttribute('data-tier'))).toEqual(['ended', 'busy']))
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /Close unneeded/ })).toBeTruthy()
    fireEvent.keyDown(window, { key: 'Escape', code: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Close unneeded' })).toBeNull())
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).queryByRole('tab', { name: /Close unneeded/ })).toBeNull()
    expect(posts.filter(([p]) => p.endsWith('/close'))).toHaveLength(0)
  })

  it('Esc closes the page tab in front and returns to the last terminal tab; while a page is in front the terminal never gets the keyboard', async () => {
    const a = row({ label: 'claude' })
    world = { sessions: [a], tabs: { [a.id]: { title: 'hbr', agent_id: 'cc-a', chat: chat() } } }
    page()
    await waitFor(() => expect(tabTexts()).toEqual(['hbr']))
    fireEvent.click(screen.getByRole('button', { name: 'Choose what to open' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^Resume…/ }))
    const search = await screen.findByRole('searchbox', { name: 'Search by name or agent id' })
    search.focus()
    // Window actions that hand the keyboard back to the terminal (a sidebar toggle) leave it on the page.
    key('BracketRight', { alt: true })
    key('BracketRight', { alt: true })
    await new Promise((r) => setTimeout(r, 20))
    expect(document.activeElement).not.toBe(screen.getByTestId('xterm-input'))
    expect(screen.getByRole('region', { name: 'Agents' }).contains(document.activeElement)).toBe(true)
    fireEvent.keyDown(document.activeElement!, { key: 'x' })
    expect(posts.filter(([p]) => p.endsWith('/type'))).toHaveLength(0)

    fireEvent.keyDown(window, { key: 'Escape', code: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Agents' })).toBeNull())
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).queryByRole('tab', { name: /Agents/ })).toBeNull()
    expect(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /hbr/ }).getAttribute('aria-selected')).toBe('true')
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('xterm-input')))
  })
})

describe('switching workspaces', () => {
  it('follows the last-tab map written in another window while showing the fallback tab', async () => {
    const a = row({ project: 'kelp', label: 'first' })
    const b = row({ project: 'kelp', label: 'second' })
    world = { sessions: [a, b] }
    page('?ws=kelp')
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a.id))
    const key = 'sp-aqua-ws-tabs'
    const value = JSON.stringify({ 'p:kelp': b.id })
    act(() => {
      localStorage.setItem(key, value)
      window.dispatchEvent(new StorageEvent('storage', { key, newValue: value }))
    })
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(b.id))
  })

  it('a workspace opens on the tab last in front there, also after a reload', async () => {
    const a1 = row({ label: 'a-one' })
    const a2 = row({ label: 'a-two' })
    const b1 = row({ project: 'kelp', label: 'b-one' })
    world = { sessions: [a1, a2, b1] }
    const first = page()
    // it opens on kelp (the newest terminal); harbor first opens on its first tab
    fireEvent.click(await screen.findByRole('button', { name: /\+1/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: /harbor/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a1.id))
    fireEvent.click(within(screen.getByRole('tablist', { name: 'Chats' })).getByRole('tab', { name: /a-two/ }))
    expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a2.id)
    // to kelp through the folded "+1", then back to harbor the same way
    fireEvent.click(screen.getByRole('button', { name: /\+1/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: /kelp/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(b1.id))
    fireEvent.click(screen.getByRole('button', { name: /\+1/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: /harbor/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a2.id))
    // after a reload the remembered tab per workspace still holds
    fireEvent.click(screen.getByRole('button', { name: /\+1/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: /kelp/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(b1.id))
    first.unmount()
    // the window reopens on kelp's tab; harbor still opens on a-two
    page()
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(b1.id))
    fireEvent.click(await screen.findByRole('button', { name: /\+1/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: /harbor/ }))
    await waitFor(() => expect(screen.getByTestId('screen').getAttribute('data-sid')).toBe(a2.id))
  })

  it('remembers an empty project selected in the sidebar', async () => {
    world = { sessions: [row({ label: 'harbor-one' })] }
    const first = page()
    fireEvent.click(await screen.findByRole('button', { name: 'Left sidebar' }))
    const sidebar = within(screen.getByRole('navigation', { name: 'Workspaces' }))
    fireEvent.click(sidebar.getByRole('button', { name: /projects without terminals/ }))
    fireEvent.click(sidebar.getByRole('button', { name: 'lumen' }))
    expect(screen.getByText('No terminal in this workspace.')).toBeTruthy()
    first.unmount()
    page()
    expect(await screen.findByText('No terminal in this workspace.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Workspaces' })).toHaveTextContent('lumen')
  })
})

describe('health and time in the window', () => {
  it('the work counter in the title row: the modes square, a small label when folded; only in the main window', async () => {
    world = { sessions: [row({ label: 'calendar-overlap' })], time: { running: [], project: { harbor: 10 }, total: 20 } }
    const { container, unmount } = page()
    await screen.findByRole('tablist', { name: 'Chats' })
    // Unfolded, the counter is the modes square's value (Auto); folded, a small label.
    await waitFor(() => expect(container.querySelector('[data-window-title-grid] [data-timer-modes="auto"]')).toBeTruthy())
    key('KeyT', { alt: true })
    await waitFor(() => expect(container.querySelector('[data-folded]')).toBeTruthy())
    expect(container.querySelector('[data-health-label]')).toBeTruthy()
    unmount()
    const a = row({ label: 'solo' })
    world = { sessions: [a], time: { running: [], project: {}, total: 0 } }
    const other = page(`?detached=${a.id}`)
    await screen.findByTestId('screen')
    expect(other.container.querySelector('[data-health-label], [data-timer-modes]')).toBeNull()
  })
})

describe('Antigravity error and survey banners', () => {
  it('shows stopped-on-error banner and survey banner with Close button that types 0 only on click', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 5, 0).getTime() / 1000)
    const tab = row({
      label: 'ag-worker', agent_id: 'ag-11223344', state: 'waiting', program: 'agy',
      startup_question: 'survey',
      agent_error: { text: '⚠ NOT_FOUND (code 404): Requested entity was not found', at },
    })
    world = { sessions: [tab] }
    page()
    await screen.findByRole('tablist', { name: 'Chats' })
    expect(await screen.findByText('stopped on error, 14:05')).toBeTruthy()
    expect(screen.getByText('⚠ NOT_FOUND (code 404): Requested entity was not found')).toBeTruthy()
    expect(screen.getByText('agy is waiting for a survey answer')).toBeTruthy()
    expect(posts.filter(([path]) => path.endsWith('/type'))).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(posts).toContainEqual([`/api/terminal/sessions/${tab.id}/type`, { text: '0', enter: false, actor: 'operator' }]))
  })

  it('shows waiting-for-permission banner and tab status with first command line and sends no keys', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 34, 0).getTime() / 1000)
    const cmd = 'cd "/tmp/demo-app" && pytest -q'
    const tab = row({
      label: 'ag-critic', agent_id: 'ag-55667788', state: 'waiting', program: 'agy',
      agent_permission: { text: cmd, at },
    })
    world = { sessions: [tab] }
    page()
    const tabBtn = await screen.findByRole('tab', { name: /ag-critic.*waiting for permission, since 14:34/ })
    expect(tabBtn.getAttribute('title')).toContain(cmd)
    expect(await screen.findByText('waiting for permission, since 14:34')).toBeTruthy()
    expect(screen.getByText(cmd)).toBeTruthy()
    expect(posts.filter(([path]) => path.endsWith('/type'))).toEqual([])
  })

  it('shows waiting-for-action banner for unknown agy modal screens with their title', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 34, 0).getTime() / 1000)
    const title = 'Select migration strategy:'
    const tab = row({
      label: 'ag-modal', agent_id: 'ag-99887766', state: 'waiting', program: 'agy',
      agent_permission: { text: title, at, kind: 'action' },
    })
    world = { sessions: [tab] }
    page()
    await screen.findByRole('tab', { name: /ag-modal.*waiting for action in agy, since 14:34/ })
    expect(await screen.findByText('waiting for action in agy, since 14:34')).toBeTruthy()
    expect(screen.getByText(title)).toBeTruthy()
    expect(posts.filter(([path]) => path.endsWith('/type'))).toEqual([])
  })

  it('shows waiting-for-action tab status, banner, and message wait reason for agy feedback survey without typing', async () => {
    const at = Math.floor(new Date(2026, 11, 11, 2, 46, 0).getTime() / 1000)
    const title = "How's the CLI experience so far? Help us improve:"
    const tab = row({
      label: 'ag-survey', agent_id: 'ag-11223399', state: 'waiting', program: 'agy',
      agent_permission: { text: title, at, kind: 'action' },
    })
    world = {
      sessions: [tab],
      waitingMessages: [
        { id: 'msg_11112222', from_agent: 'cc-00000001', to_agent: 'ag-11223399', sent_at: '2026-12-11T02:46:00', reason: 'action', age_seconds: 120 },
      ],
    }
    page()
    const tabBtn = await screen.findByRole('tab', { name: /ag-survey.*waiting for action in agy, since 02:46/ })
    expect(tabBtn.getAttribute('title')).toContain(title)
    expect(await screen.findByText('waiting for action in agy, since 02:46')).toBeTruthy()
    expect(screen.getByText(title)).toBeTruthy()
    expect(await screen.findByLabelText(/The agent is waiting for action in agy\./)).toBeTruthy()
    expect(posts.filter(([path]) => path.endsWith('/type'))).toEqual([])
  })

  it('keeps CircleAlert and StallWord for sign-in/question stalls without repeating startup/permission phrases in the tooltip', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 34, 0).getTime() / 1000)
    const cmd = 'pytest -q'
    const signinTab = row({
      label: 'codex-login', agent_id: 'codex-11111111', state: 'working', program: 'codex',
      startup_question: 'login',
      stall: { code: 'signin', since: '2026-12-17T10:55:00', screen: 'Welcome to Codex', agent_id: 'codex-11111111' },
    })
    const questionTab = row({
      label: 'ag-perm', agent_id: 'ag-22222222', state: 'waiting', program: 'agy',
      agent_permission: { text: cmd, at },
      stall: { code: 'question', since: '2026-12-17T10:55:00', screen: 'Allow command?', agent_id: 'ag-22222222' },
    })
    const asleepTab = row({
      label: 'cc-sleep', agent_id: 'cc-33333333', state: 'waiting', program: 'claude',
      stall: { code: 'asleep', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-33333333', why: 'message_waits' },
    })
    world = { sessions: [signinTab, questionTab, asleepTab] }
    page()
    const loginBtn = await screen.findByRole('tab', { name: /codex-login/ })
    expect(loginBtn.querySelector('svg.lucide-circle-alert')).toBeTruthy()
    expect(loginBtn.querySelector('[data-stall="signin"]')).toHaveTextContent('sign-in')
    expect(loginBtn.getAttribute('title')).toContain('Its program shows its sign-in screen.')
    expect(loginBtn.getAttribute('title')).not.toContain('Waiting for sign-in')

    const permBtn = screen.getByRole('tab', { name: /ag-perm/ })
    expect(permBtn.querySelector('svg.lucide-circle-alert')).toBeTruthy()
    expect(permBtn.querySelector('[data-stall="question"]')).toHaveTextContent('question')
    expect(permBtn.getAttribute('title')).toContain('Its program asks a question of its own.')
    expect(permBtn.getAttribute('title')).toContain(cmd)
    expect(permBtn.getAttribute('title')).not.toContain('waiting for permission, since')

    const sleepBtn = screen.getByRole('tab', { name: /cc-sleep/ })
    expect(sleepBtn.querySelector('svg.lucide-circle-alert')).toBeNull()
    expect(sleepBtn.querySelector('[data-stall="asleep"]')).toHaveTextContent('asleep')
  })

  it('keeps offline and asleep agents out of the window waiting badge and renders OfflineBand in-flow below the title row', async () => {
    const offlineTab = row({
      label: 'syn-offline', agent_id: 'cc-44444444', state: 'waiting', program: 'claude',
      stall: { code: 'offline', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-44444444' },
    })
    const asleepTab = row({
      label: 'syn-asleep', agent_id: 'cc-55555555', state: 'waiting', program: 'claude',
      stall: { code: 'asleep', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-55555555', why: 'message_waits' },
    })
    world = {
      sessions: [offlineTab, asleepTab],
      readSessions: () => answer({
        sessions: [offlineTab, asleepTab],
        counts: { waiting: 2 },
        network: { down_since: '2026-12-17T10:55:00' },
      }),
    }
    page()
    await screen.findByRole('tab', { name: /syn-offline/ })
    const wsBtn = screen.getByRole('button', { name: 'Workspaces' })
    expect(wsBtn.textContent).not.toContain('●')
    const band = document.querySelector('[data-stall-band]') as HTMLElement
    const titleRow = document.querySelector('[data-window-title]') as HTMLElement
    expect(band).toBeTruthy()
    expect(titleRow).toBeTruthy()
    // Band is an in-flow sibling right after the title row inside the window frame (never an overlay over it).
    expect(titleRow.nextElementSibling).toBe(band)
    expect(band.className).not.toContain('absolute')
    expect(document.querySelector('[data-stall="offline"]')).toBeNull()
  })

  it('never says "your turn" or "Waits for your answer" in offline/asleep tab tooltips and keeps command text matching key names', async () => {
    const twentySixMinAgo = Math.floor(Date.now() / 1000) - 26 * 60
    const offlineTab = row({
      label: 'syn-offline-26m', agent_id: 'cc-44444444', state: 'waiting', program: 'claude',
      last_output: twentySixMinAgo,
      stall: { code: 'offline', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-44444444' },
    })
    const asleepTab = row({
      label: 'syn-asleep-26m', agent_id: 'cc-55555555', state: 'waiting', program: 'claude',
      last_output: twentySixMinAgo,
      stall: { code: 'asleep', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-55555555', why: 'message_waits' },
    })
    const permUpdateTab = row({
      label: 'syn-perm-cmd', agent_id: 'cc-66666666', state: 'waiting', program: 'agy',
      agent_permission: { text: 'update', at: twentySixMinAgo, kind: 'permission' },
      stall: { code: 'question', question: 'permission', since: '2026-12-17T10:55:00', screen: 'update', agent_id: 'cc-66666666' },
    })
    world = {
      sessions: [offlineTab, asleepTab, permUpdateTab],
      readSessions: () => answer({
        sessions: [offlineTab, asleepTab, permUpdateTab],
        counts: { waiting: 3 },
        network: { down_since: '2026-12-17T10:55:00' },
      }),
    }
    page()
    await screen.findByRole('tab', { name: /syn-offline-26m/ })

    for (const name of [/syn-offline-26m/, /syn-asleep-26m/]) {
      const tab = screen.getByRole('tab', { name })
      const tip = tab.getAttribute('title') ?? ''
      expect(tip).not.toContain('your turn')
      expect(tip).not.toContain('Waits for your answer')
    }
    const permTab = screen.getByRole('tab', { name: /syn-perm-cmd/ })
    expect(permTab.getAttribute('title')).toContain('The agent is waiting for operator permission.')
    expect(permTab.getAttribute('title')).toContain(' update ')
  })

  it('represents waiting/offline and waiting/asleep terminals in right-sidebar Stats without dropping them or saying your turn', async () => {
    const offlineTab = row({
      label: 'syn-stats-off', agent_id: 'cc-77777777', state: 'waiting', program: 'claude',
      stall: { code: 'offline', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-77777777' },
    })
    const asleepTab = row({
      label: 'syn-stats-asleep', agent_id: 'cc-88888888', state: 'waiting', program: 'claude',
      stall: { code: 'asleep', since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-88888888', why: 'message_waits' },
    })
    world = {
      sessions: [offlineTab, asleepTab],
      readSessions: () => answer({
        sessions: [offlineTab, asleepTab],
        counts: { waiting: 2 },
        network: { down_since: '2026-12-17T10:55:00' },
      }),
    }
    page()
    await screen.findByRole('tab', { name: /syn-stats-off/ })
    fireEvent.click(screen.getByRole('button', { name: /right sidebar|show right/i }))
    fireEvent.click(screen.getByRole('tab', { name: 'Stats' }))
    const list = await screen.findByRole('list', { name: 'Terminals by state' })
    expect(list.textContent).toContain('1 no network')
    expect(list.textContent).toContain('1 asleep')
    expect(list.textContent).not.toContain('your turn')
  })

  it('keeps tab B context menu open when a delayed chat memory POST from closed tab A menu finishes', async () => {
    const tabA = row({ label: 'alpha-agent', agent_id: 'cc-syn-alpha', state: 'working', program: 'claude' })
    const tabB = row({ label: 'beta-agent', agent_id: 'cc-syn-beta', state: 'working', program: 'claude' })
    world = { sessions: [tabA, tabB], groups: [] }

    let resolvePostA: ((res: Response) => void) | null = null
    const baseFetch = globalThis.fetch
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      const path = String(url)
      if (init?.method === 'POST' && path.startsWith('/api/chats/cc-syn-alpha/memory/mode')) {
        posts.push([path, JSON.parse(String(init.body ?? '{}'))])
        return new Promise<Response>((resolve) => { resolvePostA = resolve })
      }
      if (path.includes('/api/chats/') && path.includes('/memory')) {
        const aid = path.includes('cc-syn-alpha') ? 'cc-syn-alpha' : 'cc-syn-beta'
        return answer({
          project: 'harbor',
          agent_id: aid,
          state: {
            enabled: true,
            source: 'project',
            chat_mode: 'inherit',
            project_mode: 'on',
            global_enabled: false,
            project: 'harbor',
          },
          coverage: { total_turns: 0, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
          topics: [],
          fragments: [],
          expanded: {},
        })
      }
      return baseFetch(url, init)
    }))

    page()
    const elA = await screen.findByRole('tab', { name: /alpha-agent/ })
    const elB = await screen.findByRole('tab', { name: /beta-agent/ })

    // Open menu A, click Off (POST A stays in-flight).
    fireEvent.contextMenu(elA)
    const memBlockA = await waitFor(() => {
      const el = document.querySelector('[data-tab-memory="cc-syn-alpha"]') as HTMLElement | null
      expect(el).toBeTruthy()
      return el!
    })
    fireEvent.click(memBlockA.querySelector('[data-tab-memory-choice="off"]') as HTMLButtonElement)
    await waitFor(() => expect(resolvePostA).not.toBeNull())

    // Close menu A (Escape) and open menu B while POST A is still pending.
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.contextMenu(elB)
    await waitFor(() => {
      expect(document.querySelector('[data-tab-memory="cc-syn-beta"]')).toBeTruthy()
    })

    // Resolve POST A -> POST targeted cc-syn-alpha, and menu B MUST remain open!
    await act(async () => {
      resolvePostA!(new Response(JSON.stringify({
        project: 'harbor',
        agent_id: 'cc-syn-alpha',
        state: {
          enabled: false,
          source: 'chat',
          chat_mode: 'off',
          project_mode: 'on',
          global_enabled: false,
          project: 'harbor',
        },
      }), { status: 200, headers: { 'content-type': 'application/json' } }))
    })

    expect(posts.some(([p, b]) => p.startsWith('/api/chats/cc-syn-alpha/memory/mode') && (b as { enabled: boolean }).enabled === false)).toBe(true)
    expect(document.querySelector('[data-tab-memory="cc-syn-beta"]')).toBeTruthy()
  })

  it('keeps open terminal menu when /api/terminal/tabs rebinds the same terminal id from chat A to chat B while A POST is pending', async () => {
    const sharedTerm = row({ label: 'rebound-shell', agent_id: 'cc-syn-alpha', state: 'working', program: 'claude' })
    world = {
      sessions: [sharedTerm],
      groups: [],
      tabs: {
        [sharedTerm.id]: { title: 'alpha-title', agent_id: 'cc-syn-alpha', chat: { tool: 'claude-code' } },
      },
    }

    let resolvePostA: ((res: Response) => void) | null = null
    const baseFetch = globalThis.fetch
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      const path = String(url)
      if (init?.method === 'POST' && path.startsWith('/api/chats/cc-syn-alpha/memory/mode')) {
        posts.push([path, JSON.parse(String(init.body ?? '{}'))])
        return new Promise<Response>((resolve) => { resolvePostA = resolve })
      }
      if (path.includes('/api/chats/') && path.includes('/memory')) {
        const aid = path.includes('cc-syn-alpha') ? 'cc-syn-alpha' : 'cc-syn-beta'
        return answer({
          project: 'harbor',
          agent_id: aid,
          state: {
            enabled: true,
            source: 'project',
            chat_mode: 'inherit',
            project_mode: 'on',
            global_enabled: false,
            project: 'harbor',
          },
          coverage: { total_turns: 0, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
          topics: [],
          fragments: [],
          expanded: {},
        })
      }
      return baseFetch(url, init)
    }))

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={['/term']}><TermApp /></MemoryRouter></QueryClientProvider>)
    const tabEl = await screen.findByRole('tab', { name: /alpha-title|rebound-shell/ })

    // Open menu on sharedTerm while bound to cc-syn-alpha and click Off (POST A pending).
    fireEvent.contextMenu(tabEl)
    const blockA = await waitFor(() => {
      const el = document.querySelector('[data-tab-memory="cc-syn-alpha"]') as HTMLElement | null
      expect(el).toBeTruthy()
      return el!
    })
    fireEvent.click(blockA.querySelector('[data-tab-memory-choice="off"]') as HTMLButtonElement)
    await waitFor(() => expect(resolvePostA).not.toBeNull())

    // While the SAME menu remains open, /api/terminal/tabs updates so sharedTerm.id is now bound to cc-syn-beta!
    world.tabs = {
      [sharedTerm.id]: { title: 'beta-title', agent_id: 'cc-syn-beta', chat: { tool: 'claude-code' } },
    }
    await act(async () => {
      await qc.invalidateQueries()
    })
    await waitFor(() => {
      expect(document.querySelector('[data-tab-memory="cc-syn-beta"]')).toBeTruthy()
    })

    // Resolve POST A -> the still-open menu (now bound to cc-syn-beta) MUST stay open!
    await act(async () => {
      resolvePostA!(new Response(JSON.stringify({
        project: 'harbor',
        agent_id: 'cc-syn-alpha',
        state: {
          enabled: false,
          source: 'chat',
          chat_mode: 'off',
          project_mode: 'on',
          global_enabled: false,
          project: 'harbor',
        },
      }), { status: 200, headers: { 'content-type': 'application/json' } }))
    })

    expect(document.querySelector('[data-tab-memory="cc-syn-beta"]')).toBeTruthy()
  })
})
