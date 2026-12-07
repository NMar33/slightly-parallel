import { describe, expect, it } from 'vitest'

import { guarded, runBatch, verdict, type BatchDeps, type BatchResult, type Launch, type SessionRow } from './batch'

const launch = (agent: string, cmd: Launch['cmd'] = 'claude'): Launch => ({ agent, cmd, preview: { cwd: '/w', command: `${cmd} -r ${agent}`, resume_revision: `rev-${agent}` } })

/** A fake world: a clock moved by sleep, sessions per tick, opens that resolve to a new tab id. */
function world(script: (sid: string, tick: number) => Partial<SessionRow> | null, opts: { failOpen?: string[] } = {}) {
  let clock = 0
  const opened: string[] = []
  const born = new Map<string, number>()
  const deps: BatchDeps = {
    open: async (l) => {
      await Promise.resolve()
      if (opts.failOpen?.includes(l.agent)) return { error: 'the server said no' }
      const sid = `s-${l.agent}`
      opened.push(l.agent)
      born.set(sid, clock)
      return { sid }
    },
    sessions: async () => [...born.entries()].flatMap(([sid, at]) => {
      const row = script(sid, clock - at)
      return row ? [{ id: sid, state: 'shell', program: 'bash', ...row } as SessionRow] : []
    }),
    sleep: async (ms) => { clock += ms; await Promise.resolve() },
    now: () => clock,
  }
  return { deps, opened }
}

describe('the verdict on one launched tab', () => {
  it('started when the agent CLI is in front and the tab is not at its shell', () => {
    expect(verdict({ id: 's', state: 'waiting', program: 'claude' }, 'claude', 'cc-a')).toEqual({ state: 'started' })
    expect(verdict({ id: 's', state: 'working', program: 'codex' }, 'codex', 'cx-a')).toEqual({ state: 'started' })
    expect(verdict({ id: 's', state: 'shell', program: 'bash' }, 'claude', 'cc-a')).toBeNull()
    expect(verdict({ id: 's', state: 'running', program: 'sudo' }, 'claude', 'cc-a')).toBeNull()
    expect(verdict({ id: 's', state: 'ended', program: '' }, 'claude', 'cc-a')).toEqual({ state: 'failed', reason: 'the terminal ended' })
  })

  it('an npm Codex shows node in front: started when the tab is linked to this agent and busy or waiting', () => {
    expect(verdict({ id: 's', state: 'running', program: 'node', agent_id: 'cx-a' }, 'codex', 'cx-a')).toEqual({ state: 'started' })
    expect(verdict({ id: 's', state: 'waiting', program: 'node', agent_id: 'cx-a' }, 'codex', 'cx-a')).toEqual({ state: 'started' })
    // Not linked to this agent, or at its shell: not yet.
    expect(verdict({ id: 's', state: 'running', program: 'node', agent_id: '' }, 'codex', 'cx-a')).toBeNull()
    expect(verdict({ id: 's', state: 'running', program: 'node', agent_id: 'cx-b' }, 'codex', 'cx-a')).toBeNull()
    expect(verdict({ id: 's', state: 'shell', program: 'node', agent_id: 'cx-a' }, 'codex', 'cx-a')).toBeNull()
  })
})

describe('the re-check before each launch', () => {
  it('a chat a tab took over while it waited in the queue is skipped, never launched twice', async () => {
    const held = new Set<string>()
    const opened: string[] = []
    let clock = 0
    const deps: BatchDeps = {
      open: guarded(async (l) => { opened.push(l.agent); return { sid: `s-${l.agent}` } },
        async (agent) => (held.has(agent) ? `tab of ${agent}` : null)),
      sessions: async () => opened.map((a) => ({ id: `s-${a}`, state: 'waiting', program: 'claude' })),
      sleep: async (ms) => { clock += ms },
      now: () => clock,
    }
    const results: Record<string, BatchResult> = {}
    await runBatch(['a', 'b', 'c', 'd'].map((x) => launch(x)), deps, (agent, r) => {
      results[agent] = r
      // While a and b launch, c is resumed from the dashboard.
      if (agent === 'a' && r.state === 'starting') held.add('c')
    }, { cancelled: false })
    expect(opened).toEqual(['a', 'b', 'd'])
    expect(results.c).toEqual({ state: 'skipped', reason: 'tab of c' })
  })
})

describe('resuming several chats', () => {
  it('launches one or two at a time, never all at once, and verifies each', async () => {
    const w = world((_sid, tick) => (tick >= 3000 ? { state: 'waiting', program: 'claude' } : { state: 'shell', program: 'bash' }))
    const results: Record<string, BatchResult> = {}
    // In flight: from «starting» to its verdict.
    let inFlight = 0
    let most = 0
    await runBatch(['a', 'b', 'c', 'd', 'e'].map((x) => launch(x)), w.deps, (agent, r) => {
      if (r.state === 'starting') most = Math.max(most, ++inFlight)
      else inFlight--
      results[agent] = r
    }, { cancelled: false })
    expect(most).toBe(2)
    expect(inFlight).toBe(0)
    expect(w.opened).toEqual(['a', 'b', 'c', 'd', 'e'])
    expect(Object.values(results).map((r) => r.state)).toEqual(['started', 'started', 'started', 'started', 'started'])
  })

  it('a tab still at its shell after the timeout failed; a tab at sudo is waiting for input; an open refused failed', async () => {
    const w = world((sid) => (sid === 's-sudo' ? { state: 'running', program: 'sudo' } : { state: 'shell', program: 'bash' }), { failOpen: ['nope'] })
    const results: Record<string, BatchResult> = {}
    await runBatch([launch('stuck'), launch('sudo'), launch('nope')], w.deps, (agent, r) => { results[agent] = r }, { cancelled: false })
    expect(results.stuck).toEqual({ state: 'failed', reason: 'the tab is still at its shell after 20 s: the command may have been lost' })
    expect(results.sudo).toEqual({ state: 'waiting', reason: 'sudo' })
    expect(results.nope).toEqual({ state: 'failed', reason: 'the server said no' })
  })

  it('a cancel stops the ones not launched yet', async () => {
    const w = world(() => ({ state: 'waiting', program: 'claude' }))
    const results: Record<string, BatchResult> = {}
    const run = { cancelled: false }
    await runBatch([launch('a'), launch('b'), launch('c'), launch('d')], w.deps, (agent, r) => {
      results[agent] = r
      if (r.state === 'started') run.cancelled = true
    }, run)
    expect(results.d).toEqual({ state: 'cancelled' })
    expect(w.opened.length).toBeLessThan(4)
  })
})
