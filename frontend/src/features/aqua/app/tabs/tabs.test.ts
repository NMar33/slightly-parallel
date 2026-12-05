import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AquaSession } from '../model'
import { factsOf, markNamed, noteOscTitle, tabTitle, type TabInfo } from './facts'
import { STRIP_DEFAULT, dotsOf, parseStrip, partValue, setStrip, shownSlots, useStripSettings } from './strip'
import { agentOf, offeredAgents, plusItems, type PlusActions } from './Plus'

const row = (p: Partial<AquaSession> = {}): AquaSession => ({
  id: 't1', kind: 'shell', label: 'claude', project: 'harbor', cwd: '/h', command: 'claude', agent_id: '', task_id: '',
  created: '', backend: 'tmux', state: 'working', program: 'claude', last_output: 0, ...p,
})
const info = (p: Partial<TabInfo> = {}, chat: Partial<NonNullable<TabInfo['chat']>> | null = {}): TabInfo => ({
  title: '', agent_id: 'cc-a',
  chat: chat === null ? null : { name: '', tool: 'claude-code', tasks_done: 0, tasks_all: 0, branches: 0, ctx_pct: null, ctx_size: null, ctx_at: '', ...chat },
  ...p,
})

beforeEach(() => localStorage.clear())

describe('a tab\'s title', () => {
  it('goes: the operator\'s name, the title seen live, tmux\'s title, the chat\'s name, the label; never the project', () => {
    const s = row()
    expect(tabTitle(s, info({}, { name: 'Pricing' }), {}, [])).toBe('Pricing')
    expect(tabTitle(s, info({ title: 'hbr-2611-18' }, { name: 'Pricing' }), {}, [])).toBe('hbr-2611-18')
    expect(tabTitle(s, info({ title: 'hbr-2611-18' }), { t1: 'live' }, [])).toBe('live')
    expect(tabTitle(row({ label: 'mine' }), info({ title: 'x' }), { t1: 'live' }, ['t1'])).toBe('mine')
    // a label that is only the project's code or a made-up word gives way to nothing better: kept
    expect(tabTitle(row({ label: 'harbor' }), undefined, {}, [])).toBe('harbor')
    expect(tabTitle(row({ label: 'release notes' }), info({}, null), {}, [])).toBe('release notes')
  })

  it('remembers the title a program set, and the names the operator gave', () => {
    noteOscTitle('t9', '  hbr-2611-18  ')
    expect(JSON.parse(localStorage.getItem('spw-osc-titles')!)).toEqual({ t9: 'hbr-2611-18' })
    noteOscTitle('t9', '')
    expect(JSON.parse(localStorage.getItem('spw-osc-titles')!)).toEqual({})
    markNamed('t9')
    expect(JSON.parse(localStorage.getItem('sp-term-named')!)).toEqual(['t9'])
  })
})

describe('a tab\'s facts', () => {
  it('waiting minutes count from the last print, only while waiting; context is null when not known', () => {
    const now = 1_800_000_000_000
    const w = factsOf(row({ state: 'waiting', last_output: now / 1000 - 26 * 60 }), info({}, { tasks_done: 1, tasks_all: 3, branches: 2, ctx_pct: 72 }), now)
    expect(w).toEqual({ branches: 2, done: 1, all: 3, waited: 26, ctx: 72, waiting: true, rhythm: null, chatId: 'cc-a' })
    const busy = factsOf(row({ state: 'working', last_output: now / 1000 - 26 * 60 }), undefined, now)
    expect(busy).toEqual({ branches: 0, done: 0, all: 0, waited: 0, ctx: null, waiting: false, rhythm: null, chatId: 't1' })
  })
})

describe('the status strip', () => {
  const f = { branches: 0, done: 1, all: 4, waited: 0, ctx: 50 as number | null, waiting: false }
  it('parts fill and colour: closed green, context grey/amber/red, waiting green to red over 30 min', () => {
    expect(partValue('closed', f)).toEqual({ v: 0.25, color: 'var(--aq-up)' })
    expect(partValue('context', { ...f, ctx: 50 }).color).toBe('var(--aq-ink3)')
    expect(partValue('context', { ...f, ctx: 75 }).color).toBe('var(--aq-wait)')
    expect(partValue('context', { ...f, ctx: 90 }).color).toBe('var(--aq-down)')
    expect(partValue('context', { ...f, ctx: null }).v).toBe(0)
    expect(partValue('waiting', f).v).toBe(0)
    expect(partValue('waiting', { ...f, waiting: true, waited: 30 }).color).toContain('var(--aq-down) 100%')
    expect(dotsOf(0)).toBe(0); expect(dotsOf(0.25)).toBe(1); expect(dotsOf(1)).toBe(5)
  })

  it('settings: parts 1–3 show the right slots, a broken value reads as the defaults, a change persists', () => {
    expect(shownSlots({ ...STRIP_DEFAULT, parts: 2 })).toEqual([0, 2])
    expect(shownSlots({ ...STRIP_DEFAULT, parts: 1 })).toEqual([2])
    expect(parseStrip('{"parts":5}')).toEqual(STRIP_DEFAULT)
    expect(parseStrip('nope')).toEqual(STRIP_DEFAULT)
    expect(parseStrip(JSON.stringify({ parts: 1, px: 4, kinds: ['waiting', 'context', 'closed'], on: false }))).toEqual({ parts: 1, px: 4, kinds: ['waiting', 'context', 'closed'], on: false })
    vi.useFakeTimers()
    setStrip({ px: 3 })
    expect(JSON.parse(localStorage.getItem('sp-term-strip')!).px).toBe(3)
    vi.useRealTimers()
    expect(typeof useStripSettings).toBe('function')
  })
})

describe('the "+" list', () => {
  const act: PlusActions = { newChat: vi.fn(), shell: vi.fn(), server: vi.fn(), agents: vi.fn(), task: vi.fn(), tidy: vi.fn() }
  const base = { agent: 'claude' as const, project: 'harbor', path: '/h', chatTitle: 'hbr', installed: { claude: true, codex: false, opencode: true }, tasks: [], act }

  it('the agent of a chat: its tool, else the program, else the command, else the default', () => {
    expect(agentOf('codex', 'claude', '', 'claude')).toBe('codex')
    expect(agentOf('claude-code', '', '', 'codex')).toBe('claude')
    expect(agentOf('', '/usr/bin/opencode', '', 'claude')).toBe('opencode')
    expect(agentOf(undefined, 'bash', 'codex --yolo', 'claude')).toBe('codex')
    expect(agentOf(undefined, 'bash', '', 'claude')).toBe('claude')
  })

  it('a plain terminal first, then one «New chat…» row and one «Resume…» row that open tabs; open tasks only, the worktree as «soon», branching only when it can (tk_e7649e7c, tk_9eaeace2)', () => {
    const items = plusItems({ ...base, tasks: [{ id: 'tk_1', title: 'a', status: 'todo' }, { id: 'tk_2', title: 'b', status: 'done' }] })
    expect(items.map((x) => x.id)).toEqual(['shell', 'agent', 'server', 'branch', 'resume', 'task', 'worktree', 'tidy'])
    expect(items[0]!.hint).toContain('/h')
    expect(items[0]!.hint).toContain('A plain click on + does the same.')
    expect(items[1]!.label).toBe('New chat…')
    // The hint names the installed agents the tab will offer.
    expect(items[1]!.hint).toContain('Claude Code, OpenCode')
    expect(items[1]!.sub).toBeUndefined()
    expect(items[3]!.run).toBeUndefined()
    expect(items[4]!.label).toBe('Resume…')
    expect(items[4]!.sub).toBeUndefined()
    expect(items[5]!.sub!.map((x) => x.id)).toEqual(['tk_1'])
    expect(items[6]!.soon).toBe(true)
    items[0]!.run!()
    expect(act.shell).toHaveBeenCalled()
    items[1]!.run!()
    expect(act.newChat).toHaveBeenCalled()
    items[4]!.run!()
    expect(act.agents).toHaveBeenCalled()
    items[5]!.sub![0]!.run()
    expect(act.task).toHaveBeenCalledWith('tk_1')
    // «Close unneeded…» last: a tab, not a sub-list (tk_62ac0568).
    expect(items[7]!.label).toBe('Close unneeded…')
    expect(items[7]!.sub).toBeUndefined()
    items[7]!.run!()
    expect(act.tidy).toHaveBeenCalled()
  })

  it('while the installed agents are not known it offers the given one only', () => {
    expect(offeredAgents(null, 'codex')).toEqual(['codex'])
    expect(offeredAgents({ claude: true, codex: false, opencode: true }, 'codex')).toEqual(['claude', 'opencode'])
    expect(plusItems({ ...base, agent: 'codex', installed: null })[1]!.hint).toContain(': Codex')
  })
})
