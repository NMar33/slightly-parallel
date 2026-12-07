import { describe, expect, it, vi } from 'vitest'

import type { AquaSession } from '../model'
import type { TerminalLimitSession } from '../../../../lib/terminalLimit'
import {
  arrangeClose, classify, defaultPick, inputOf, runClose, STALE_DAYS,
  type Candidate, type CloseDeps, type CloseResult, type CloseSource, type Input,
} from './closeList'

/** «Now»: 1 Dec 2026, 10:00 UTC, in epoch seconds. */
const NOW = Date.UTC(2026, 11, 1, 10) / 1000
const DAY = 86400

let n = 0
function src(over: Partial<AquaSession> = {}, input: Input = 'empty', seen?: Partial<TerminalLimitSession>, idle = true): CloseSource {
  const id = over.id ?? `s${++n}`
  const s = {
    id, kind: 'shell', label: id, project: 'harbor', cwd: '/h', command: '', agent_id: '', task_id: '',
    created: new Date((NOW - 3600) * 1000).toISOString(), backend: 'tmux', state: 'shell', program: 'bash', last_output: NOW - 600,
    ...over,
  } as AquaSession
  return {
    s, title: over.label ?? id, ws: `p:${s.project}`, wsName: s.project, input, idle,
    seen: seen ? { id, label: id, project: s.project, agent_id: s.agent_id, agent_kind: 'shell', created: s.created, last_activity: null, last_opened: null,
      attached: false, running: false, recent_output: false, activity: 0, memory_bytes: null, ...seen } as TerminalLimitSession : undefined,
  }
}

describe('ranking the window\'s terminals, the most unneeded first (tk_62ac0568)', () => {
  it('reads the input line at the cursor: empty only when nothing follows the first prompt sign and its space', () => {
    const at = (line: string, x = line.length) => inputOf({ readable: true, line, x })
    expect(at('nick@box:~/h$ ')).toBe('empty')
    expect(at('nick@box:~/h$')).toBe('empty')
    expect(at('~/h ❯ ')).toBe('empty')
    expect(at('% ')).toBe('empty')
    expect(at('nick@box:~/h$ git push --force')).toBe('typed')
    // Text after the cursor (moved left) is typed too.
    expect(at('nick@box:~/h$ ls', 14)).toBe('typed')
    expect(at('')).toBe('unknown')
    expect(inputOf({ readable: false, line: '', x: 0 })).toBe('unknown')
    expect(inputOf(null)).toBe('unknown')
    // The cursor's line continues a wrapped long input: typed, whatever it shows.
    expect(inputOf({ readable: true, line: 'xxxx $ ', x: 7, wrapped: true })).toBe('typed')
  })

  it('c) typed text that itself ends in a prompt sign is typed, not empty', () => {
    const at = (line: string) => inputOf({ readable: true, line, x: line.length })
    for (const line of ['$ echo 50%', 'nick@box:~$ grep x >', '$ cd a#', '$ echo $', 'nick@box:~/h$ echo a > b']) expect(at(line)).toBe('typed')
  })

  it('d) a continuation prompt (heredoc, open quote, unfinished loop) is typed', () => {
    const at = (line: string) => inputOf({ readable: true, line, x: line.length })
    for (const line of ['> ', '>', 'quote> ', 'heredoc> ', 'for dquote> ']) expect(at(line)).toBe('typed')
  })

  it('a) a shell running a script (bash in front, a child process) is in use, whatever its last line ends with', () => {
    const c = classify(src({}, 'empty', undefined, false), NOW)
    expect(c).toMatchObject({ tier: 'busy', reason: 'a command is running', warn: true })
  })

  it('b) a server tab is never empty, even at a bare prompt', () => {
    const c = classify(src({ role: 'server' }), NOW)
    expect(c.tier).toBe('busy')
    expect(c.what).toBe('server')
  })

  it('a bare shell with nothing typed is an empty shell, also with an agent link whose agent is gone (the 1 Dec reboot)', () => {
    expect(classify(src({}), NOW)).toMatchObject({ tier: 'empty', reason: 'empty shell', warn: false })
    expect(classify(src({ agent_id: 'cc-1', program: '/bin/zsh' }), NOW)).toMatchObject({ tier: 'empty', reason: 'empty shell' })
    expect(classify(src({ program: 'fish' }), NOW).tier).toBe('empty')
  })

  it('a shell with something typed, a program or an agent in front is in use: last, with a warning', () => {
    expect(classify(src({}, 'typed'), NOW)).toMatchObject({ tier: 'busy', reason: 'something is typed', warn: true })
    expect(classify(src({ state: 'running', program: 'vim' }), NOW)).toMatchObject({ tier: 'busy', what: 'program vim', warn: true })
    expect(classify(src({ state: 'waiting', program: 'claude', agent_id: 'cc-1' }), NOW)).toMatchObject({ tier: 'busy', what: 'agent Claude Code', reason: 'agent running' })
    expect(classify(src({ state: 'working', program: 'node', role: 'server' }), NOW)).toMatchObject({ tier: 'busy', what: 'server' })
    // The foreground program not known: not counted as an empty shell.
    expect(classify(src({ program: '' }), NOW).tier).not.toBe('empty')
  })

  it('an ended terminal comes next; a shell whose input could not be read is in use unless it was not opened for days', () => {
    expect(classify(src({ state: 'ended', program: '' }), NOW)).toMatchObject({ tier: 'ended', reason: 'ended', warn: false })
    expect(classify(src({}, 'unknown', { last_opened: NOW - 600 }), NOW)).toMatchObject({ tier: 'busy', reason: 'input line not read' })
    const old = classify(src({ last_output: NOW - 5 * DAY }, 'unknown', { last_opened: NOW - 5 * DAY, last_activity: NOW - 5 * DAY }), NOW)
    expect(old).toMatchObject({ tier: 'stale', reason: 'not opened for 5 days', warn: false })
    expect(STALE_DAYS).toBe(3)
  })

  it('a sleeping agent tab is resumable from the Agents page: after the ended ones, before the ones in use', () => {
    expect(classify(src({ state: 'asleep', asleep: true, agent_id: 'cc-1', program: '' }), NOW)).toMatchObject({ tier: 'asleep', reason: 'asleep: resumable' })
  })

  it('orders empty, ended, stale, asleep, in use; within a group the longest unused first', () => {
    const rows = [
      src({ id: 'busy', state: 'running', program: 'vim' }),
      src({ id: 'nap', state: 'asleep', asleep: true, agent_id: 'cc-1', program: '' }),
      src({ id: 'empty-new', last_output: NOW - 60 }),
      src({ id: 'gone', state: 'ended', program: '' }),
      src({ id: 'empty-old', last_output: NOW - 2 * DAY }),
      src({ id: 'old', last_output: NOW - 9 * DAY }, 'unknown'),
    ].map((x) => classify(x, NOW))
    expect(arrangeClose(rows, { scope: 'all', ws: '', query: '' }).map((c) => c.id)).toEqual(['empty-old', 'empty-new', 'gone', 'old', 'nap', 'busy'])
  })

  it('filters by this workspace or all, and by a search over the name, project, what it is and the reason', () => {
    const a = classify(src({ id: 'a', label: 'release notes' }), NOW)
    const b = classify({ ...src({ id: 'b', project: 'kelp' }) }, NOW)
    expect(arrangeClose([a, b], { scope: 'here', ws: 'p:kelp', query: '' }).map((c) => c.id)).toEqual(['b'])
    expect(arrangeClose([a, b], { scope: 'all', ws: 'p:kelp', query: 'RELEASE' }).map((c) => c.id)).toEqual(['a'])
    expect(arrangeClose([a, b], { scope: 'all', ws: '', query: 'kelp' }).map((c) => c.id)).toEqual(['b'])
  })

  it('selects by default only the empty and ended ones; never one in use, asleep or stale', () => {
    const rows = [
      src({ id: 'e' }), src({ id: 'x', state: 'ended', program: '' }), src({ id: 'busy' }, 'typed'),
      src({ id: 'nap', state: 'asleep', asleep: true, agent_id: 'cc-1', program: '' }), src({ id: 'old', last_output: NOW - 9 * DAY }, 'unknown'),
    ].map((x) => classify(x, NOW))
    expect(defaultPick(rows)).toEqual(['e', 'x'])
    // An ended tab the restore offer still holds is not ticked: closing it drops it from «Restore terminals».
    expect(defaultPick(rows, new Set(['x']))).toEqual(['e'])
  })
})

describe('closing the chosen terminals: re-checked one by one, the result read back (tk_62ac0568)', () => {
  /** A fake window: rows by id, what a close or sleep does to them, a clock moved by wait. */
  function world(now: Record<string, CloseSource | null>, opts: { refuse?: string[]; ignore?: string[] } = {}) {
    let clock = 0
    const live = new Map(Object.entries(now))
    const sent: string[] = []
    const deps: CloseDeps = {
      recheck: async (id) => { const x = live.get(id); return x ? classify(x, NOW) : null },
      close: async (id) => {
        sent.push(`close ${id}`)
        if (opts.refuse?.includes(id)) return 'the server said no'
        if (!opts.ignore?.includes(id)) live.delete(id)
        return null
      },
      sleep: async (id) => {
        sent.push(`sleep ${id}`)
        const x = live.get(id)
        if (x && !opts.ignore?.includes(id)) live.set(id, { ...x, s: { ...x.s, asleep: true, state: 'asleep' } })
        return null
      },
      sessions: async () => [...live.values()].flatMap((x) => (x ? [x.s] : [])),
      wait: async (ms) => { clock += ms },
      now: () => clock,
    }
    return { deps, sent, live }
  }
  const confirmed = (...xs: CloseSource[]): Candidate[] => xs.map((x) => classify(x, NOW))
  async function run(action: 'close' | 'sleep', list: Candidate[], deps: CloseDeps) {
    const results: Record<string, CloseResult> = {}
    await runClose(action, list, deps, (id, r) => { results[id] = r })
    return results
  }

  it('closes each through the close path and reports «closed» only once the terminal is gone from the list', async () => {
    const a = src({ id: 'a' })
    const b = src({ id: 'b', state: 'ended', program: '' })
    const w = world({ a, b })
    expect(await run('close', confirmed(a, b), w.deps)).toEqual({ a: { state: 'closed' }, b: { state: 'closed' } })
    expect(w.sent).toEqual(['close a', 'close b'])
  })

  it('a close the server refused, or one that left the terminal open, failed with the reason', async () => {
    const a = src({ id: 'a' })
    const b = src({ id: 'b' })
    const w = world({ a, b }, { refuse: ['a'], ignore: ['b'] })
    const r = await run('close', confirmed(a, b), w.deps)
    expect(r.a).toEqual({ state: 'failed', reason: 'the server said no' })
    expect(r.b).toEqual({ state: 'failed', reason: 'still open after 5 s' })
  })

  it('skips a tab that became busy since the confirm, and one that changed in another way; it never sends a close for them', async () => {
    const a = src({ id: 'a' })
    const b = src({ id: 'b' })
    const c = src({ id: 'c' })
    const list = confirmed(a, b, c)
    // Since the confirm: someone typed in a, b ended, c is unchanged.
    const w = world({ a: { ...a, input: 'typed' }, b: { ...b, s: { ...b.s, state: 'ended', program: '' } }, c })
    const r = await run('close', list, w.deps)
    expect(r.a).toEqual({ state: 'skipped', reason: 'now in use' })
    expect(r.b).toEqual({ state: 'skipped', reason: 'changed since the confirm' })
    expect(r.c).toEqual({ state: 'closed' })
    expect(w.sent).toEqual(['close c'])
  })

  it('a tab confirmed while in use and still the same is closed: the operator saw the warning', async () => {
    const a = src({ id: 'a', state: 'working', program: 'vim' }, 'unknown', undefined, false)
    const w = world({ a: { ...a, s: { ...a.s, state: 'running', last_output: NOW } } })
    const close = vi.fn(w.deps.close)
    expect(await run('close', confirmed(a), { ...w.deps, close })).toEqual({ a: { state: 'closed' } })
    expect(close).toHaveBeenCalledWith('a', { state: 'running', program: 'vim', agent_id: '', idle_shell: false })
  })

  it('a tab already gone before its turn counts as closed, without a request', async () => {
    const a = src({ id: 'a' })
    const w = world({ a: null })
    expect(await run('close', confirmed(a), w.deps)).toEqual({ a: { state: 'closed', reason: 'already gone' } })
    expect(w.sent).toEqual([])
  })

  it('puts agent tabs to sleep and reports «asleep» only once the list says so', async () => {
    const a = src({ id: 'a', state: 'shell', agent_id: 'cc-1' })
    const b = src({ id: 'b', state: 'shell', agent_id: 'cc-2' })
    const w = world({ a, b }, { ignore: ['b'] })
    const r = await run('sleep', confirmed(a, b), w.deps)
    expect(r.a).toEqual({ state: 'asleep' })
    expect(r.b).toEqual({ state: 'failed', reason: 'not asleep after 5 s' })
  })

  it('reports each row as it works on it, one at a time', async () => {
    const a = src({ id: 'a' })
    const b = src({ id: 'b' })
    const w = world({ a, b })
    const seen: string[] = []
    await runClose('close', confirmed(a, b), w.deps, (id, r) => seen.push(`${id}:${r.state}`))
    expect(seen).toEqual(['a:working', 'a:closed', 'b:working', 'b:closed'])
  })
})
