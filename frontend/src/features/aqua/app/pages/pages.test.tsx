import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { BUSY_TURNS, activity, dayOf, lastStop } from './activity'
import { arrange, liveFromSession, rowsOf, type Live, type ProjectAgent } from './agentsList'
import type { AquaSession } from '../model'
import { useState } from 'react'

import { AgentsPage } from './AgentsPage'
import type { BatchDeps } from './batch'
import { useResumeMany } from './useResumeMany'
import { NewChatPage, startOptions } from './NewChatPage'

/** Epoch seconds of a local time `daysAgo` days before 1 Dec 2026, at hh:mm. */
const at = (daysAgo: number, hh: number, mm = 0) => new Date(2026, 11, 1 - daysAgo, hh, mm).getTime() / 1000
/** «Now»: 1 Dec 2026, 10:00 local. */
const NOW = at(0, 10)

describe('the activity index (tk_9eaeace2)', () => {
  it('the last stop is the end of the last stretch before the most recent long silence across the project', () => {
    // Worked yesterday until 23:30, back at 09:00 today: the stop is 23:30 yesterday.
    expect(lastStop([at(1, 14), at(1, 23, 30), at(0, 9), at(0, 9, 30)], NOW)).toBe(at(1, 23, 30))
    // No turn since 23:30 yesterday and it is 10:00 now: the silence up to now is the gap.
    expect(lastStop([at(1, 14), at(1, 23, 30)], NOW)).toBe(at(1, 23, 30))
    // Steady work with no long silence: no stop.
    expect(lastStop([at(0, 7), at(0, 8), at(0, 9), at(0, 9, 50)], NOW)).toBeNull()
    expect(lastStop([], NOW)).toBeNull()
  })

  it('one message a day for a week is a 7-day streak', () => {
    const a = activity([0, 1, 2, 3, 4, 5, 6].map((d) => at(d, 9)), null, NOW)
    expect(a.facts.streak).toBe(7)
    expect(a.facts.weekDays).toBe(7)
    expect(a.reasons[0]).toBe('7-day streak')
    // A streak counts back from yesterday while today has none yet.
    expect(activity([1, 2, 3].map((d) => at(d, 9)), null, NOW).facts.streak).toBe(3)
    // A missed day breaks it.
    expect(activity([0, 2, 3].map((d) => at(d, 9)), null, NOW).facts.streak).toBe(1)
  })

  it('written to just before the last stop counts as active at the last stop', () => {
    const stop = at(1, 23, 30)
    const late = activity([at(1, 22, 45)], stop, NOW)
    expect(late.facts.atStop).toBe(true)
    expect(late.reasons[0]).toBe('active at the last stop')
    // Earlier that day is not «at the stop».
    expect(activity([at(1, 15)], stop, NOW).facts.atStop).toBe(false)
  })

  it('a heavy day a few days ago counts; the busiest day names the reason', () => {
    const heavy = Array.from({ length: BUSY_TURNS + 5 }, (_, i) => at(2, 10, i))
    const some = Array.from({ length: BUSY_TURNS }, (_, i) => at(4, 10, i))
    const a = activity([...heavy, ...some], null, NOW)
    expect(a.facts.busyDaysAgo).toBe(2)
    expect(a.reasons).toContain('busy 2 days ago')
    expect(activity(Array.from({ length: BUSY_TURNS - 1 }, (_, i) => at(2, 10, i)), null, NOW).facts.busyDaysAgo).toBeNull()
  })

  it('counts calendar days exactly across a daylight-saving change', () => {
    const tz = process.env.TZ
    // Auckland: local midnight sits at 11:00 or 12:00 UTC, where rounding a local midnight's day count goes wrong.
    process.env.TZ = 'Pacific/Auckland'
    try {
      // Summer time ends on 5 Apr 2026 and starts on 27 Sep 2026.
      const local = (m: number, d: number, hh: number) => new Date(2026, m, d, hh).getTime() / 1000
      expect(dayOf(local(3, 6, 9)) - dayOf(local(3, 5, 9))).toBe(1)
      expect(dayOf(local(8, 28, 9)) - dayOf(local(8, 27, 9))).toBe(1)
      expect(dayOf(local(8, 27, 0)) - dayOf(local(8, 26, 23))).toBe(1)
      // A week of one message a day across each change is a 7-day streak.
      for (const [m, d] of [[3, 8], [8, 30]] as const) {
        const week = [0, 1, 2, 3, 4, 5, 6].map((k) => local(m, d - k, 9))
        expect(activity(week, null, local(m, d, 10)).facts.streak).toBe(7)
      }
    } finally {
      if (tz === undefined) delete process.env.TZ
      else process.env.TZ = tz
    }
  })

  it('ranks the chat I will likely need today above an old busy one; a silent chat is quiet', () => {
    const stop = at(1, 23, 30)
    const steady = activity([at(3, 9), at(2, 9), at(1, 23)], stop, NOW)
    const oldBusy = activity(Array.from({ length: 40 }, (_, i) => at(5, 10, i)), stop, NOW)
    expect(steady.score).toBeGreaterThan(oldBusy.score)
    const quiet = activity([], stop, NOW)
    expect(quiet.score).toBe(0)
    expect(quiet.reasons).toEqual(['quiet this week'])
  })
})

const agents: ProjectAgent[] = [
  { agent_id: 'cc-steady', name: 'steady', tool: 'claude-code', resumable: true, last_active: at(1, 23), turns_7d: 3, times: [at(3, 9), at(2, 9), at(1, 23)] },
  { agent_id: 'cx-old', name: 'Old codex', tool: 'codex', resumable: true, last_active: at(0, 9, 55), turns_7d: 1, times: [at(0, 9, 55)] },
  { agent_id: 'oc-x', name: '', tool: 'opencode', resumable: false, last_active: at(9, 9), turns_7d: 0, times: [at(9, 9)] },
  { agent_id: 'cc-run', name: 'alpha runner', tool: 'claude-code', resumable: true, last_active: at(5, 9), turns_7d: 1, times: [at(5, 9)] },
]
const live: Record<string, Live> = { 'cc-run': { sid: 't1', title: 'runner tab', asleep: false }, 'oc-x': { sid: 't2', title: 'sleepy', asleep: true } }
const liveOf = (a: string) => live[a] ?? null

describe('the agents list: sorting, grouping, filtering', () => {
  const rows = rowsOf(agents, liveOf, NOW)
  const ids = (o: Parameters<typeof arrange>[1]) => arrange(rows, o).map((g) => [g.title, g.rows.map((r) => r.agent_id)])

  it('sorts by the activity index by default, by last activity, by name', () => {
    const one = { group: 'none' as const, show: 'all' as const, query: '' }
    expect(ids({ ...one, sort: 'index' })[0]![1]).toEqual(['cc-steady', 'cx-old', 'cc-run', 'oc-x'])
    expect(ids({ ...one, sort: 'last' })[0]![1]).toEqual(['cx-old', 'cc-steady', 'cc-run', 'oc-x'])
    // A chat with no name sorts by its id.
    expect(ids({ ...one, sort: 'name' })[0]![1]).toEqual(['cc-run', 'oc-x', 'cx-old', 'cc-steady'])
  })

  it('groups by tool in the tools\' order, or not at all', () => {
    expect(ids({ sort: 'index', group: 'tool', show: 'all', query: '' })).toEqual([
      ['Claude Code', ['cc-steady', 'cc-run']], ['Codex', ['cx-old']], ['OpenCode', ['oc-x']],
    ])
  })

  it('filters running / not running, and by text on the name and the agent id', () => {
    const o = { sort: 'index' as const, group: 'none' as const }
    expect(ids({ ...o, show: 'running', query: '' })[0]![1]).toEqual(['cc-run'])
    // A sleeping tab is not running.
    expect(ids({ ...o, show: 'stopped', query: '' })[0]![1]).toEqual(['cc-steady', 'cx-old', 'oc-x'])
    expect(ids({ ...o, show: 'all', query: 'CODEX' })[0]![1]).toEqual(['cx-old'])
    expect(ids({ ...o, show: 'all', query: 'oc-' })[0]![1]).toEqual(['oc-x'])
    expect(arrange(rows, { ...o, show: 'all', query: 'nothing' })).toEqual([])
  })

  it('liveFromSession forwards state, starting, stall and asleep from AquaSession', () => {
    const s = {
      id: 't-stall',
      state: 'working',
      starting: false,
      asleep: false,
      stall: { code: 'offline', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' },
      agent_error: { text: 'oops', at: 100 },
      agent_permission: { text: 'allow', at: 101, kind: 'permission' },
      startup_question: 'survey',
    } as AquaSession
    expect(liveFromSession(s, 'runner tab')).toEqual({
      sid: 't-stall',
      title: 'runner tab',
      asleep: false,
      state: 'working',
      starting: false,
      stall: s.stall,
      error: s.agent_error,
      permission: s.agent_permission,
      survey: true,
    })
  })
})

describe('the «New chat» page', () => {
  it('offers a list of ways to start, each with a line; a click or its key starts it', () => {
    const start = vi.fn()
    const options = startOptions(['claude', 'codex', 'opencode'], start)
    expect(options.map((o) => o.label)).toEqual(['Claude Code', 'Codex', 'OpenCode'])
    expect(options.every((o) => o.description.length > 10)).toBe(true)
    render(<NewChatPage where="/h" options={options} />)
    fireEvent.click(screen.getByRole('button', { name: /^Codex/ }))
    expect(start).toHaveBeenLastCalledWith('codex')
    fireEvent.keyDown(screen.getByRole('region', { name: 'New chat' }), { key: '3' })
    expect(start).toHaveBeenLastCalledWith('opencode')
    expect(startOptions(['codex'], start).map((o) => o.id)).toEqual(['agent:codex'])
  })
})

describe('the «Agents» page', () => {
  const fetched: string[] = []
  beforeEach(() => {
    fetched.length = 0
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      const path = String(url)
      fetched.push(path)
      const json = (b: unknown) => Promise.resolve(new Response(JSON.stringify(b), { status: 200, headers: { 'content-type': 'application/json' } }))
      if (path.startsWith('/api/terminal/project-agents?project=harbor')) return json({ agents, days: 14 })
      if (path === '/api/terminal/project-agents/cc-steady/preview') {
        return json({ first: [{ turn: 1, at: '2026-11-28T09:00:00', role: 'user', text: 'first ask' }], last: [{ turn: 9, at: '2026-11-30T23:00:00', role: 'agent', text: 'last answer' }], more: true })
      }
      return Promise.resolve(new Response('{}', { status: 404 }))
    }))
  })
  afterEach(() => vi.unstubAllGlobals())

  const mount = (lookup: (agentId: string) => Live | null = liveOf) => {
    const on = { go: vi.fn(), wake: vi.fn(), resume: vi.fn() }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><AgentsPage project="harbor" now={NOW * 1000} liveOf={lookup} onGo={on.go} onWake={on.wake} onResume={on.resume} /></QueryClientProvider>)
    return on
  }
  const order = () => [...document.querySelectorAll('tr[data-agent]')].map((r) => r.getAttribute('data-agent'))

  it('lists every chat grouped by tool, sorted by the index; the reason in a tooltip; the right action per chat', async () => {
    const on = mount()
    await waitFor(() => expect(order()).toEqual(['cc-steady', 'cc-run', 'cx-old', 'oc-x']))
    const steady = document.querySelector('tr[data-agent="cc-steady"]') as HTMLElement
    expect(within(steady).getByText('cc-steady')).toBeTruthy()
    expect(within(steady).getByText('Claude Code')).toBeTruthy()
    expect(within(steady).getByText('3 turns in 7 days')).toBeTruthy()
    expect(steady.querySelector('[data-index]')!.getAttribute('title')).toContain('active at the last stop')
    // Running: go to its tab.
    fireEvent.click(within(document.querySelector('tr[data-agent="cc-run"]') as HTMLElement).getByRole('button', { name: /open in tab runner tab/ }))
    expect(on.go).toHaveBeenCalledWith('t1')
    // Asleep in a tab: wake that tab.
    fireEvent.click(within(document.querySelector('tr[data-agent="oc-x"]') as HTMLElement).getByRole('button', { name: /Wake/ }))
    expect(on.wake).toHaveBeenCalledWith('t2')
    // Not running: one-click Resume (a Codex chat too).
    fireEvent.click(within(document.querySelector('tr[data-agent="cx-old"]') as HTMLElement).getByRole('button', { name: /Resume/ }))
    expect(on.resume).toHaveBeenCalledWith('cx-old')
  })

  it('opens a running Codex chat in its existing tab', async () => {
    const on = mount((id) => id === 'cx-old' ? { sid: 't-restored', title: 'restored Codex', asleep: false } : liveOf(id))
    await waitFor(() => expect(order()).toContain('cx-old'))
    const codex = within(document.querySelector('tr[data-agent="cx-old"]') as HTMLElement)
    expect(codex.queryByRole('button', { name: /Resume/ })).toBeNull()
    fireEvent.click(codex.getByRole('button', { name: /open in tab restored Codex/ }))
    expect(on.go).toHaveBeenCalledWith('t-restored')
    expect(on.resume).not.toHaveBeenCalled()
  })

  it('shows the same state/stall dot as the tab strip on the «open in tab» button (never static working)', async () => {
    const cases: Array<{ name: string; live: Live; cls: string; label: string }> = [
      { name: 'working', live: { sid: 't-work', title: 'work tab', asleep: false, state: 'working' }, cls: 'working', label: 'working' },
      { name: 'waiting', live: { sid: 't-wait', title: 'wait tab', asleep: false, state: 'waiting' }, cls: 'waiting', label: 'your turn' },
      { name: 'starting', live: { sid: 't-start', title: 'start tab', asleep: false, state: 'unknown', starting: true }, cls: 'idle', label: 'starting…' },
      { name: 'offline', live: { sid: 't-off', title: 'off tab', asleep: false, state: 'working', stall: { code: 'offline', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' } }, cls: 'idle', label: 'no network' },
      { name: 'signin', live: { sid: 't-sign', title: 'sign tab', asleep: false, state: 'working', stall: { code: 'signin', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' } }, cls: 'waiting', label: 'working' },
      { name: 'question', live: { sid: 't-q', title: 'q tab', asleep: false, state: 'waiting', stall: { code: 'question', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' } }, cls: 'waiting', label: 'your turn' },
      { name: 'not_running', live: { sid: 't-nr', title: 'nr tab', asleep: false, state: 'working', stall: { code: 'not_running', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' } }, cls: 'idle', label: 'not running' },
      { name: 'asleep stall', live: { sid: 't-as', title: 'as tab', asleep: false, state: 'working', stall: { code: 'asleep', since: '2026-12-01T09:50:00', screen: '', agent_id: 'cc-run' } }, cls: 'asleep', label: 'asleep' },
      { name: 'ended', live: { sid: 't-end', title: 'end tab', asleep: false, state: 'ended' }, cls: 'idle', label: 'ended' },
    ]
    for (const c of cases) {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const view = render(
        <QueryClientProvider client={qc}>
          <AgentsPage project="harbor" now={NOW * 1000} liveOf={(id) => id === 'cc-run' ? c.live : null} onGo={vi.fn()} onWake={vi.fn()} onResume={vi.fn()} />
        </QueryClientProvider>,
      )
      await waitFor(() => expect(document.querySelector('tr[data-agent="cc-run"]')).toBeTruthy())
      const btn = within(document.querySelector('tr[data-agent="cc-run"]') as HTMLElement).getByRole('button', { name: new RegExp(`open in tab ${c.live.title}`) })
      const dot = within(btn).getByRole('img', { name: c.label })
      expect(dot.className).toContain(`aq-dot ${c.cls}`)
      if (c.cls !== 'working') expect(dot.className).not.toContain('working')
      view.unmount()
    }
  })

  it('sorts, groups and filters from its controls; the preview loads only when a row opens', async () => {
    mount()
    await waitFor(() => expect(order()).toHaveLength(4))
    fireEvent.change(screen.getByRole('combobox', { name: 'Group by' }), { target: { value: 'none' } })
    fireEvent.change(screen.getByRole('combobox', { name: 'Sort by' }), { target: { value: 'last' } })
    expect(order()).toEqual(['cx-old', 'cc-steady', 'cc-run', 'oc-x'])
    fireEvent.change(screen.getByRole('combobox', { name: 'Show' }), { target: { value: 'running' } })
    expect(order()).toEqual(['cc-run'])
    fireEvent.change(screen.getByRole('combobox', { name: 'Show' }), { target: { value: 'all' } })
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search by name or agent id' }), { target: { value: 'steady' } })
    expect(order()).toEqual(['cc-steady'])

    expect(fetched.some((p) => p.includes('/preview'))).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'First and last messages of steady' }))
    expect(await screen.findByText('first ask')).toBeTruthy()
    expect(screen.getByText('last answer')).toBeTruthy()
    expect(fetched.filter((p) => p.includes('/preview'))).toEqual(['/api/terminal/project-agents/cc-steady/preview'])
  })
})

describe('the «Agents» page: resume several at once', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      const json = (b: unknown) => Promise.resolve(new Response(JSON.stringify(b), { status: 200, headers: { 'content-type': 'application/json' } }))
      if (String(url).startsWith('/api/terminal/project-agents?project=harbor')) return json({ agents, days: 14 })
      return Promise.resolve(new Response('{}', { status: 404 }))
    }))
  })
  afterEach(() => vi.unstubAllGlobals())

  /**
   * A fake window: tabs open as s-<agent>; `starts` says which agents' CLIs
   * come up; `gate` holds each launch's verification until released, so a
   * test can act mid-batch.
   */
  function fakeWindow(starts: Set<string>, sudo = new Set<string>()) {
    let clock = 0
    const opened: string[] = []
    let gates: Array<() => void> = []
    let gated = false
    const deps: BatchDeps = {
      open: async (l) => { opened.push(l.agent); return { sid: `s-${l.agent}` } },
      sessions: async () => {
        if (gated) await new Promise<void>((done) => gates.push(done))
        return opened.map((a) => (sudo.has(a) ? { id: `s-${a}`, state: 'running', program: 'sudo' } : starts.has(a)
          ? { id: `s-${a}`, state: 'waiting', program: a.startsWith('cx') ? 'codex' : 'claude' }
          : { id: `s-${a}`, state: 'shell', program: 'bash' }))
      },
      sleep: async (ms) => { clock += ms },
      now: () => clock,
    }
    const preview = async (id: string) => ({ cwd: `/work/${id}`, command: `resume-cmd ${id}`, resume_revision: `rev-${id}` })
    /** The window: it holds the batch; the Agents tab can be shown and hidden. */
    function Window() {
      const many = useResumeMany({ preview, deps, trusted: () => true })
      const [shown, setShown] = useState(true)
      const qc = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }))[0]
      return (
        <QueryClientProvider client={qc}>
          <button type="button" onClick={() => setShown((v) => !v)}>toggle the tab</button>
          {shown && <AgentsPage project="harbor" now={NOW * 1000} liveOf={liveOf} onGo={vi.fn()} onWake={vi.fn()} onResume={vi.fn()} many={many} />}
        </QueryClientProvider>
      )
    }
    return {
      opened, mount: () => render(<Window />),
      hold: () => { gated = true },
      release: () => { gated = false; const g = gates; gates = []; g.forEach((f) => f()) },
    }
  }
  const box = (id: string) => within(document.querySelector(`tr[data-agent="${id}"]`) as HTMLElement).getByRole('checkbox') as HTMLInputElement
  const rowsLoaded = () => waitFor(() => expect(document.querySelectorAll('tr[data-agent]')).toHaveLength(4))
  const confirmAll = async (n: number) => {
    fireEvent.click(screen.getByRole('button', { name: new RegExp(`Resume selected \\(${n}\\)`) }))
    const name = n === 1 ? 'Resume 1 chat' : `Resume ${n} chats`
    const dialog = await screen.findByRole('dialog', { name })
    await waitFor(() => expect(within(dialog).getByRole('button', { name }).hasAttribute('disabled')).toBe(false))
    return dialog
  }

  it('only chats no tab holds and that can resume are selectable; «select all» follows the filter', async () => {
    fakeWindow(new Set()).mount()
    await rowsLoaded()
    expect(box('cc-run').disabled).toBe(true)      // running in a tab
    expect(box('oc-x').disabled).toBe(true)        // asleep in a tab (and no session)
    expect(box('cc-steady').disabled).toBe(false)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search by name or agent id' }), { target: { value: 'codex' } })
    fireEvent.click(screen.getByRole('button', { name: 'Select all shown' }))
    expect(screen.getByRole('button', { name: /Resume selected \(1\)/ })).toBeTruthy()
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search by name or agent id' }), { target: { value: '' } })
    expect(box('cx-old').checked).toBe(true)
    expect(box('cc-steady').checked).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Select all shown' }))
    expect(screen.getByRole('button', { name: /Resume selected \(2\)/ })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.getByRole('button', { name: /Resume selected \(0\)/ }).hasAttribute('disabled')).toBe(true)
  })

  it('one confirm lists every chat with its command and folder; the results show per row; failed ones stay ticked and retry alone', async () => {
    const starts = new Set(['cc-steady'])
    const w = fakeWindow(starts)
    w.mount()
    await rowsLoaded()
    fireEvent.click(box('cc-steady'))
    fireEvent.click(box('cx-old'))
    const dialog = await confirmAll(2)
    expect(within(dialog).getByText('resume-cmd cc-steady')).toBeTruthy()
    expect(within(dialog).getByText('resume-cmd cx-old')).toBeTruthy()
    expect(within(dialog).getByText('Terminal folder: /work/cx-old')).toBeTruthy()
    expect([...dialog.querySelectorAll('[data-confirm]')].map((x) => x.getAttribute('data-confirm'))).toEqual(['cc-steady', 'cx-old'])
    expect(w.opened).toEqual([])
    fireEvent.click(within(dialog).getByRole('button', { name: 'Resume 2 chats' }))

    await waitFor(() => expect(document.querySelector('tr[data-agent="cx-old"] [data-result]')?.getAttribute('data-result')).toBe('failed'))
    expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.getAttribute('data-result')).toBe('started')
    expect(document.querySelector('tr[data-agent="cx-old"] [data-result]')?.textContent).toContain('still at its shell')
    expect(box('cc-steady').checked).toBe(false)
    expect(box('cx-old').checked).toBe(true)
    expect([...w.opened].sort()).toEqual(['cc-steady', 'cx-old'])

    // Retry: only the failed one.
    starts.add('cx-old')
    const again = await confirmAll(1)
    fireEvent.click(within(again).getByRole('button', { name: 'Resume 1 chat' }))
    await waitFor(() => expect(document.querySelector('tr[data-agent="cx-old"] [data-result]')?.getAttribute('data-result')).toBe('started'))
    expect(w.opened.filter((a) => a === 'cc-steady')).toHaveLength(1)
    expect(w.opened.filter((a) => a === 'cx-old')).toHaveLength(2)
  })

  it('a batch survives the tab being hidden and opened again, which shows its live results; no second batch while it runs', async () => {
    const w = fakeWindow(new Set(['cc-steady', 'cx-old']))
    w.mount()
    await rowsLoaded()
    fireEvent.click(box('cc-steady'))
    fireEvent.click(box('cx-old'))
    const dialog = await confirmAll(2)
    w.hold()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Resume 2 chats' }))
    await waitFor(() => expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.getAttribute('data-result')).toBe('starting'))

    // Hide the tab mid-batch, open it again: the batch is still running, its results shown.
    fireEvent.click(screen.getByRole('button', { name: 'toggle the tab' }))
    expect(document.querySelector('[data-page="agents"]')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'toggle the tab' }))
    await rowsLoaded()
    expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.getAttribute('data-result')).toBe('starting')
    expect(screen.getByRole('button', { name: /Resume selected/ }).hasAttribute('disabled')).toBe(true)
    expect(screen.getByRole('button', { name: 'Cancel the rest' })).toBeTruthy()

    w.release()
    await waitFor(() => expect(document.querySelector('tr[data-agent="cx-old"] [data-result]')?.getAttribute('data-result')).toBe('started'))
    expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.getAttribute('data-result')).toBe('started')
    expect([...w.opened].sort()).toEqual(['cc-steady', 'cx-old'])
  })

  it('a tab held by sudo says the command may have been lost, and the chat stays ticked to resume again', async () => {
    fakeWindow(new Set(), new Set(['cc-steady'])).mount()
    await rowsLoaded()
    fireEvent.click(box('cc-steady'))
    const dialog = await confirmAll(1)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Resume 1 chat' }))
    await waitFor(() => expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.getAttribute('data-result')).toBe('waiting'))
    expect(document.querySelector('tr[data-agent="cc-steady"] [data-result]')?.textContent)
      .toBe('sudo asked for a password; the command may have been lost — resume it again')
    expect(box('cc-steady').checked).toBe(true)
  })

  it('shows stopped-on-error timestamp and tooltip on the agent row when its live tab hit an error (tk_653de388)', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 5, 0).getTime() / 1000)
    const liveOf = (id: string) => id === 'cc-steady'
      ? { sid: 't11223344', title: 'worker', asleep: false, error: { text: '⚠ NOT_FOUND (code 404)', at } }
      : null
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><AgentsPage project="harbor" now={NOW * 1000} liveOf={liveOf} onGo={vi.fn()} onWake={vi.fn()} onResume={vi.fn()} /></QueryClientProvider>)
    await rowsLoaded()
    const errEl = await screen.findByText('stopped on error, 14:05')
    expect(errEl.getAttribute('title')).toBe('⚠ NOT_FOUND (code 404)')
  })

  it('shows waiting-for-permission timestamp and first command line on the agent row (tk_91e72c49)', async () => {
    const at = Math.floor(new Date(2026, 11, 10, 14, 34, 0).getTime() / 1000)
    const cmd = 'cd "/tmp/demo-app" && pytest -q'
    const liveOf = (id: string) => id === 'cc-steady'
      ? { sid: 't55667788', title: 'critic', asleep: false, permission: { text: cmd, at } }
      : null
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><AgentsPage project="harbor" now={NOW * 1000} liveOf={liveOf} onGo={vi.fn()} onWake={vi.fn()} onResume={vi.fn()} /></QueryClientProvider>)
    await rowsLoaded()
    const permEl = await screen.findByText(`waiting for permission, since 14:34 · ${cmd}`)
    expect(permEl.getAttribute('title')).toBe(cmd)
  })

  it('shows waiting-for-action label for unknown agy modal and feedback survey on the agent row (tk_91e72c49, tk_653de388)', async () => {
    const at = Math.floor(new Date(2026, 11, 11, 2, 46, 0).getTime() / 1000)
    const title = "How's the CLI experience so far? Help us improve:"
    const liveOf = (id: string) => id === 'cc-steady'
      ? { sid: 't55667788', title: 'survey', asleep: false, permission: { text: title, at, kind: 'action' as const } }
      : null
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><AgentsPage project="harbor" now={NOW * 1000} liveOf={liveOf} onGo={vi.fn()} onWake={vi.fn()} onResume={vi.fn()} /></QueryClientProvider>)
    await rowsLoaded()
    const actEl = await screen.findByText(`waiting for action in agy, since 02:46 · ${title}`)
    expect(actEl.getAttribute('title')).toBe(title)
  })
})
