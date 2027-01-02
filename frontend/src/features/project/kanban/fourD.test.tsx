import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import '@testing-library/jest-dom/vitest'

import { toast } from '../../../components/primitives'
import { TasksKanban } from '../TasksKanban'
import { TaskAddModal } from './TaskEditor'
import { boardDrops } from './board/drops'
import { TASK_WINDOW_INITIAL_TAB_KEY } from './board/initialTab'
import {
  LAYER_DOT_COLORS,
  agentMoveForDrop,
  buildFractalColumns,
  buildStackHeadMap,
  effectiveAttentionOf,
  effectiveOriginOf,
  normalizeReviewStage,
  ownerNow,
  parseDropTarget,
  partitionCollapsedReview,
  partitionFromAgents,
  queuePriorityOf,
  resolveFractalColumnKey,
  reviewStageForDrop,
  reviewStageOf,
  secondLayerMark,
  shortOwner,
  sortByAttention,
  teamCaption,
  type TaskParticipantView,
  type TaskAgentStateView,
  type TaskRow,
} from './model'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
  sessionStorage.clear()
})

function makeAgentState(overrides: Partial<TaskAgentStateView> = {}): TaskAgentStateView {
  return {
    seq: 1,
    agent_status: 'doing',
    agent_substage: 'working',
    transition_kind: 'move',
    reason: 'Implementing board slice',
    owner_agent: 'ag-9f12bc34',
    role: 'working',
    ball: 'agent',
    waiting_on: '',
    worktree: '../.worktrees/board',
    branch: 'feat/four-d',
    sha: '11223344',
    next_step: 'Run unit tests',
    goal_check: '',
    submission_id: '',
    note_id: '',
    note_version: 0,
    at: '2026-12-10T12:00:00',
    ...overrides,
  }
}

function stubBoardFetch(
  initialTasks: TaskRow[],
  posts: Array<{ url: string; body: Record<string, unknown> }> = [],
) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posts.push({ url, body: JSON.parse(String(init.body || '{}')) })
      return Response.json({})
    }
    if (url.startsWith('/api/settings')) return Response.json({ groups: [] })
    if (url.startsWith('/api/tasks/lanes?')) return Response.json({ lanes: ['UI'] })
    if (url.startsWith('/api/tasks?')) return Response.json({ tasks: initialTasks })
    // The task window's Review and Task Thread tabs read the task's thread.
    const thread = /^\/api\/tasks\/([^/?]+)\/thread/.exec(url)
    if (thread) {
      const task = initialTasks.find((row) => row.id === decodeURIComponent(thread[1]!))
      return Response.json({
        task_id: task?.id ?? thread[1], project: task?.project ?? 'harbor', task_title: task?.title ?? '', task_text: '',
        status: task?.status ?? 'todo', priority_queue: 'p2', lane: '',
        effective_origin: 'human', effective_human_attention: 'may_need',
        agent_state: task?.agent_state ?? null, assessment: null,
        auto_complexity: { level: 'normal', returns_n: 0, critic_rounds_n: 0, files_touched_n: 0, git_unavailable: false },
        active_card: null, entries: [], batch_slices: [], item_comments: [],
      })
    }
    return Response.json({})
  }))
  return posts
}

function renderBoard(tasks: TaskRow[]) {
  const posts: Array<{ url: string; body: Record<string, unknown> }> = []
  stubBoardFetch(tasks, posts)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TasksKanban projectCode="harbor" />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { posts }
}

describe('4D domain derivations & second-layer indicator (Choice 2 · 1)', () => {
  it('maps legacy next/backlog and high/med/low into P1 · P2 · P3 and respects the human attention floor', () => {
    expect(queuePriorityOf({ id: 't1', status: 'next' })).toBe('p1')
    expect(queuePriorityOf({ id: 't2', status: 'backlog' })).toBe('p3')
    expect(queuePriorityOf({ id: 't3', status: 'todo', priority: 'high' })).toBe('p1')
    expect(queuePriorityOf({ id: 't4', status: 'todo', priority: 'low' })).toBe('p3')
    expect(queuePriorityOf({ id: 't5', status: 'todo', priority: '' })).toBe('p2')

    const humanTask: TaskRow = { id: 'h1', status: 'todo', origin: 'human' }
    expect(effectiveOriginOf(humanTask)).toBe('human')
    expect(effectiveAttentionOf(humanTask)).toBe('may_need')

    const thinkTask: TaskRow = { id: 'h2', status: 'todo', origin: 'human', think_at: '2026-12-10T10:00:00' }
    expect(effectiveAttentionOf(thinkTask)).toBe('critical')

    // Many files touched is a fact about size; only critic rounds and returns raise the level.
    const facts = { level: 'complex' as const, returns_n: 0, critic_rounds_n: 0, files_touched_n: 95, git_unavailable: false }
    expect(effectiveAttentionOf({ ...humanTask, auto_complexity: facts })).toBe('may_need')
    expect(effectiveAttentionOf({ ...humanTask, auto_complexity: { ...facts, critic_rounds_n: 3 } })).toBe('critical')
    expect(effectiveAttentionOf({ ...humanTask, auto_complexity: { ...facts, returns_n: 2 } })).toBe('critical')

    const internalAgentTask: TaskRow = {
      id: 'a1',
      status: 'agent',
      origin: 'agent',
      agent_state: makeAgentState({ agent_status: 'doing', ball: 'agent' }),
    }
    expect(effectiveOriginOf(internalAgentTask)).toBe('agent')
    expect(effectiveAttentionOf(internalAgentTask)).toBe('internal')
  })

  it('produces the exact 5-tone palette, short owner·role caption in doing, empty untouched card, and symmetric Agent board dot', () => {
    expect(shortOwner('ag-a1b2c3d4')).toBe('ag-a1b2')
    expect(shortOwner('cc-d4c3b2a1')).toBe('cc-d4c3')

    // Untouched human card on My board -> null (no dot, no text)
    expect(secondLayerMark({ id: 'u1', status: 'todo' }, 'my')).toBeNull()

    // Queued / parked -> silver, no mono
    const queued = secondLayerMark({
      id: 'q1',
      status: 'todo',
      agent_state: makeAgentState({ agent_status: 'todo', agent_substage: '' }),
    }, 'my')
    expect(queued).toMatchObject({ tone: 'silver', color: LAYER_DOT_COLORS.silver, mono: '' })

    // Doing / working -> indigo + mono owner·role
    const working = secondLayerMark({
      id: 'w1',
      status: 'todo',
      agent_state: makeAgentState({
        agent_status: 'doing',
        agent_substage: 'working',
        owner_agent: 'ag-9f12bc34',
        role: 'working',
      }),
    }, 'my')
    expect(working).toMatchObject({
      tone: 'indigo',
      color: LAYER_DOT_COLORS.indigo,
      mono: 'ag-9f12 · working',
    })
    expect(working?.tooltip).toContain('doing / working')
    expect(working?.tooltip).toContain('feat/four-d')
    expect(working?.tooltip).toContain('Implementing board slice')

    // Doing / verifying -> lavender + mono owner·role
    const verifying = secondLayerMark({
      id: 'v1',
      status: 'doing',
      agent_state: makeAgentState({
        agent_status: 'doing',
        agent_substage: 'verifying',
        owner_agent: 'ag-3c3c0002',
        role: 'reviewing',
      }),
    }, 'my')
    expect(verifying).toMatchObject({
      tone: 'lavender',
      color: LAYER_DOT_COLORS.lavender,
      mono: 'ag-3c3c · reviewing',
    })

    // Review / to_launch & doing_blocked (and the old clarify) -> muted lilac-rose, no mono
    for (const sub of ['to_launch', 'doing_blocked', 'clarify'] as const) {
      const waiting = secondLayerMark({
        id: `c_${sub}`,
        status: 'todo',
        agent_state: makeAgentState({ agent_status: 'review', agent_substage: sub }),
      }, 'my')
      expect(waiting).toMatchObject({ tone: 'lilac-rose', color: LAYER_DOT_COLORS['lilac-rose'], mono: '' })
    }

    // Review / to_accept with nothing to decide (and the old ready_to_close) & Done -> brand teal, no mono
    for (const sub of ['to_accept', 'ready_to_close', 'inspect'] as const) {
      const clean = secondLayerMark({
        id: `r_${sub}`,
        status: 'doing',
        agent_state: makeAgentState({ agent_status: 'review', agent_substage: sub }),
      }, 'my')
      expect(clean).toMatchObject({ tone: 'teal', color: LAYER_DOT_COLORS.teal, mono: '' })
    }
    expect(secondLayerMark({
      id: 'd1', status: 'doing', agent_state: makeAgentState({ agent_status: 'done', agent_substage: '' }),
    }, 'my')?.tone).toBe('teal')

    // Review / to_accept that is critical, or has an open question or leftover -> muted lilac-rose
    const accept = makeAgentState({ agent_status: 'review', agent_substage: 'to_accept' })
    expect(secondLayerMark({
      id: 'ac', status: 'doing', agent_state: accept, effective_human_attention: 'critical',
    }, 'my')?.tone).toBe('lilac-rose')
    for (const kind of ['question', 'leftover'] as const) {
      expect(secondLayerMark({
        id: `ao_${kind}`,
        status: 'doing',
        agent_state: accept,
        effective_human_attention: 'may_need',
        open_items: [{
          item_id: 'i1', submission_id: 's1', position: 1, item_kind: kind, text: 'Open point',
          status: 'open', resolution: '', spawned_task_id: '', comment: '',
        }],
      }, 'my')?.tone).toBe('lilac-rose')
    }

    // Symmetric My board dot when viewing Agent board
    expect(secondLayerMark({ id: 's1', status: 'todo' }, 'agent')?.tone).toBe('silver')
    expect(secondLayerMark({ id: 's2', status: 'doing' }, 'agent')?.tone).toBe('indigo')
    expect(secondLayerMark({ id: 's3', status: 'review' }, 'agent')?.tone).toBe('lilac-rose')
    expect(secondLayerMark({ id: 's4', status: 'done' }, 'agent')?.tone).toBe('teal')
  })

  it('keeps entire stacks in their stack head subcolumn when To do is expanded', () => {
    const tasks: TaskRow[] = [
      { id: 'head', status: 'todo', priority: 'p1', stack_id: 'head', position: '10' },
      { id: 'tail', status: 'todo', priority: 'p3', stack_id: 'head', position: '20' },
    ]
    const stackHeads = buildStackHeadMap(tasks, 'my')
    const visibleMacroKeys = new Set(['unclassified', 'agent', 'todo', 'parked', 'doing', 'review', 'done'])
    const opts = {
      layer: 'my' as const,
      visibleMacroKeys,
      expandedCols: { todo: true },
      todoAxis: 'queue' as const,
      stackHeads,
    }
    expect(resolveFractalColumnKey(tasks[0]!, opts)).toBe('todo:queue:p1')
    expect(resolveFractalColumnKey(tasks[1]!, opts)).toBe('todo:queue:p1')
  })

  it('partitions From agents (Critical vs May need, no Internal) and caps only Ready to close in collapsed Review', () => {
    const fromAgents = partitionFromAgents([
      { id: 'int', status: 'agent', origin: 'agent', effective_human_attention: 'internal' },
      { id: 'may', status: 'agent', origin: 'agent', effective_human_attention: 'may_need' },
      { id: 'crit', status: 'agent', origin: 'agent', effective_human_attention: 'critical' },
    ])
    expect(fromAgents.critical.map((t) => t.id)).toEqual(['crit'])
    expect(fromAgents.mayNeed.map((t) => t.id)).toEqual(['may'])

    const reviewItems: TaskRow[] = [
      { id: 'r_ready_1', status: 'review', agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_accept' }), effective_human_attention: 'may_need' },
      { id: 'r_launch', status: 'review', agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_launch' }), effective_human_attention: 'may_need' },
      { id: 'r_ready_2', status: 'review', agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_accept' }), effective_human_attention: 'internal' },
      { id: 'r_ready_3', status: 'review', agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'ready_to_close' }), effective_human_attention: 'internal' },
    ]
    const part = partitionCollapsedReview(reviewItems, 2)
    // `r_launch` takes 1 of the 2 slots; only 1 clean delivery fits, 2 are hidden.
    expect(part.attention.map((t) => t.id)).toEqual(['r_launch'])
    expect(part.shownReady.map((t) => t.id)).toEqual(['r_ready_1'])
    expect(part.hiddenReadyCount).toBe(2)
    expect(part.totalReadyCount).toBe(3)

    // A critical delivery is never capped: it stays with what needs a decision.
    const critical: TaskRow = {
      id: 'r_crit', status: 'review', effective_human_attention: 'critical',
      agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_accept' }),
    }
    expect(partitionCollapsedReview([...reviewItems, critical], 1).attention.map((t) => t.id)).toEqual(['r_launch', 'r_crit'])
  })
})

describe('Review stages: To launch · Doing (blocked) · To accept', () => {
  const inReview = (sub: TaskAgentStateView['agent_substage'], extra: Partial<TaskRow> = {}): TaskRow => ({
    id: `tk_${sub || 'empty'}`,
    status: 'doing',
    agent_state: makeAgentState({ agent_status: 'review', agent_substage: sub, ball: 'operator' }),
    ...extra,
  })

  it('reads the three stages and the old names as their new ones', () => {
    expect(normalizeReviewStage('to_launch')).toBe('to_launch')
    expect(normalizeReviewStage('doing_blocked')).toBe('doing_blocked')
    expect(normalizeReviewStage('to_accept')).toBe('to_accept')
    expect(normalizeReviewStage('clarify')).toBe('to_launch')
    expect(normalizeReviewStage('inspect')).toBe('to_accept')
    expect(normalizeReviewStage('ready_to_close')).toBe('to_accept')
    expect(normalizeReviewStage('')).toBeNull()
    expect(normalizeReviewStage('working')).toBeNull()

    expect(reviewStageOf(inReview('to_launch'))).toBe('to_launch')
    expect(reviewStageOf(inReview('doing_blocked'))).toBe('doing_blocked')
    expect(reviewStageOf(inReview('to_accept'))).toBe('to_accept')
    expect(reviewStageOf(inReview('clarify'))).toBe('to_launch')
    expect(reviewStageOf(inReview('inspect'))).toBe('to_accept')
    expect(reviewStageOf(inReview('ready_to_close'))).toBe('to_accept')
  })

  it('places a card with no substage by its report: reported waits to be accepted, the rest to launch', () => {
    expect(reviewStageOf(inReview(''))).toBe('to_launch')
    expect(reviewStageOf(inReview('', { agent_done_at: '2026-12-14T10:00:00' }))).toBe('to_accept')
    // The stage does not follow attention: a critical unreported card is still to launch.
    expect(reviewStageOf(inReview('', { effective_human_attention: 'critical' }))).toBe('to_launch')
    // A card from before the agent layer, reported and not closed.
    expect(reviewStageOf({ id: 'old', status: 'doing', agent_done_by: 'cc-1', agent_done_at: '2026-12-01T09:00:00' })).toBe('to_accept')
  })

  it('names the expanded subcolumns and sorts every card, old substage or new, into one of them', () => {
    const cols = buildFractalColumns({ layer: 'agent', hiddenCols: {}, expandedCols: { review: true }, todoAxis: 'queue' })
    expect(cols.filter((c) => c.macroKey === 'review').map((c) => [c.key, c.subLabel, c.directionHint])).toEqual([
      ['review:sub:to_launch', 'To launch', '→ Doing'],
      ['review:sub:doing_blocked', 'Doing (blocked)', '→ Doing'],
      ['review:sub:to_accept', 'To accept', '→ Done'],
    ])
    const keys = new Set(cols.map((c) => c.key))
    const opts = {
      layer: 'agent' as const,
      visibleMacroKeys: new Set(['unclassified', 'todo', 'parked', 'doing', 'review', 'done']),
      expandedCols: { review: true },
      todoAxis: 'queue' as const,
    }
    const placed = (['to_launch', 'doing_blocked', 'to_accept', 'clarify', 'inspect', 'ready_to_close', ''] as const)
      .map((sub) => resolveFractalColumnKey(inReview(sub), opts))
    expect(placed).toEqual([
      'review:sub:to_launch', 'review:sub:doing_blocked', 'review:sub:to_accept',
      'review:sub:to_launch', 'review:sub:to_accept', 'review:sub:to_accept',
      'review:sub:to_launch',
    ])
    for (const key of placed) expect(keys.has(String(key))).toBe(true)
  })

  it('orders a Review column critical first, keeping the given order inside each level', () => {
    const rows: TaskRow[] = [
      { id: 'i1', status: 'review', effective_human_attention: 'internal' },
      { id: 'm1', status: 'review', effective_human_attention: 'may_need' },
      { id: 'c1', status: 'review', effective_human_attention: 'critical' },
      { id: 'm2', status: 'review', effective_human_attention: 'may_need' },
      { id: 'c2', status: 'review', effective_human_attention: 'critical' },
    ]
    expect(sortByAttention(rows).map((t) => t.id)).toEqual(['c1', 'c2', 'm1', 'm2', 'i1'])
    expect(rows.map((t) => t.id)).toEqual(['i1', 'm1', 'c1', 'm2', 'c2'])
  })

  it('decodes a drop on a Review subcolumn to its canonical stage, and a drop on the whole column by where the card was', () => {
    expect(parseDropTarget('review:sub:to_launch', 'agent').agentMove).toEqual({ agent_status: 'review', agent_substage: 'to_launch' })
    expect(parseDropTarget('review:sub:doing_blocked', 'agent').agentMove).toEqual({ agent_status: 'review', agent_substage: 'doing_blocked' })
    expect(parseDropTarget('review:sub:to_accept', 'agent').agentMove).toEqual({ agent_status: 'review', agent_substage: 'to_accept' })
    // A key remembered from before the rename still lands on a stage of today.
    expect(parseDropTarget('review:sub:clarify', 'agent').agentMove?.agent_substage).toBe('to_launch')
    expect(parseDropTarget('review:sub:ready_to_close', 'agent').agentMove?.agent_substage).toBe('to_accept')

    const whole = parseDropTarget('review', 'agent')
    const todo: TaskRow = { id: 'a', status: 'todo' }
    const working: TaskRow = { id: 'b', status: 'todo', agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }) }
    const reported: TaskRow = { ...working, id: 'c', agent_done_at: '2026-12-14T10:00:00' }
    const blocked = inReview('doing_blocked')
    expect(reviewStageForDrop(todo)).toBe('to_launch')
    expect(agentMoveForDrop(todo, whole)).toEqual({ agent_status: 'review', agent_substage: 'to_launch' })
    expect(agentMoveForDrop(working, whole)).toEqual({ agent_status: 'review', agent_substage: 'doing_blocked' })
    expect(agentMoveForDrop(reported, whole)).toEqual({ agent_status: 'review', agent_substage: 'to_accept' })
    // A card already in Review keeps its stage on the whole column: nothing to write.
    expect(reviewStageForDrop(blocked)).toBe('doing_blocked')
    expect(agentMoveForDrop(blocked, whole)).toBeNull()
    expect(agentMoveForDrop(blocked, parseDropTarget('review:sub:doing_blocked', 'agent'))).toBeNull()
    expect(agentMoveForDrop(inReview('clarify'), parseDropTarget('review:sub:to_launch', 'agent'))).toBeNull()
    expect(agentMoveForDrop(blocked, parseDropTarget('review:sub:to_accept', 'agent'))).toEqual({ agent_status: 'review', agent_substage: 'to_accept' })
    expect(agentMoveForDrop(working, parseDropTarget('doing:sub:working', 'agent'))).toBeNull()
    expect(agentMoveForDrop(working, parseDropTarget('doing', 'agent'))).toBeNull()
    expect(agentMoveForDrop(working, parseDropTarget('doing:sub:verifying', 'agent'))).toEqual({ agent_status: 'doing', agent_substage: 'verifying' })
    expect(agentMoveForDrop(todo, parseDropTarget('todo:queue:p1', 'agent'))).toBeNull()
    // A subcolumn always wins over where the card was.
    expect(agentMoveForDrop(working, parseDropTarget('review:sub:to_accept', 'agent'))?.agent_substage).toBe('to_accept')
    expect(agentMoveForDrop(todo, parseDropTarget('doing', 'agent'))).toEqual({ agent_status: 'doing', agent_substage: 'working' })
    expect(agentMoveForDrop(todo, parseDropTarget('todo', 'my'))).toBeNull()
  })
})

describe('4D drops: Queue P1–P3, Readiness (#think / #easy), and Agent board substages', () => {
  function setupDrops(initial: TaskRow[], layer: 'my' | 'agent', columnKeyOf: (t: TaskRow) => string) {
    let cur = initial
    const calls: Array<{ url: string; body: Record<string, unknown> }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init?.body || '{}')) })
      return new Response('{}', { status: 200 })
    }))
    const drops = boardDrops({
      tasks: cur,
      setTasks: (u) => { cur = typeof u === 'function' ? u(cur) : u },
      columnKeyOf,
      today: '2026-12-10',
      sorts: {},
      setPendingDrop: () => {},
      setArchived: async () => {},
      moveSelection: async () => {},
      setRefreshTick: () => {},
      layer,
    })
    return { drops, calls, tasks: () => cur }
  }

  it('updates priority to p1 when dropped into todo:queue:p1 while preserving integer position', async () => {
    const { drops, calls, tasks } = setupDrops(
      [
        { id: 'a', title: 'A', status: 'todo', priority: 'p1', position: '10' },
        { id: 'b', title: 'B', status: 'todo', priority: 'p2', position: '30' },
      ],
      'my',
      (t) => `todo:queue:${queuePriorityOf(t)}`,
    )
    drops.handleDrop('b', 'todo:queue:p1')
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(calls[0]).toEqual({
      url: '/api/tasks/b/update',
      body: { position: '20', priority: 'p1', actor: 'operator' },
    })
    expect(tasks().find((t) => t.id === 'b')?.priority_queue).toBe('p1')
  })

  it('tells the operator and reads the board again when the clarity write of a single drop is refused', async () => {
    const error = vi.spyOn(toast, 'error')
    let cur: TaskRow[] = [{ id: 'q1', title: 'Unclear', status: 'todo', position: '10' }]
    const urls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      urls.push(url)
      return url.endsWith('/assess')
        ? new Response(JSON.stringify({ detail: 'clarity is the operator\'s' }), { status: 403, headers: { 'Content-Type': 'application/json' } })
        : new Response('{}', { status: 200 })
    }))
    const refreshed = vi.fn()
    const drops = boardDrops({
      tasks: cur, setTasks: (u) => { cur = typeof u === 'function' ? u(cur) : u },
      columnKeyOf: () => 'todo:readiness:ready', today: '2026-12-10', sorts: {},
      setPendingDrop: () => {}, setArchived: async () => {}, moveSelection: async () => {},
      setRefreshTick: refreshed, layer: 'my',
    })
    drops.handleDrop('q1', 'todo:readiness:needs_answer')
    await waitFor(() => expect(error).toHaveBeenCalled())
    expect(urls.some((url) => url.endsWith('/api/tasks/q1/assess'))).toBe(true)
    expect(error.mock.calls[0]![0]).toBe('Could not save the task')
    expect(String(error.mock.calls[0]![1]?.description)).toContain('clarity is the operator')
    expect(refreshed).toHaveBeenCalledTimes(1)
    error.mockRestore()
  })

  it('sets #think when dropped into Think, and clears #think + sets #easy when dropped into Ready', async () => {
    const { drops, calls, tasks } = setupDrops(
      [{ id: 't1', title: 'Spec', status: 'todo', easy_at: '2026-12-09T10:00:00', position: '10' }],
      'my',
      () => 'todo:readiness:ready',
    )
    drops.handleDrop('t1', 'todo:readiness:think')
    await waitFor(() => expect(calls).toHaveLength(2))
    expect(calls[0]).toMatchObject({ url: '/api/tasks/t1/update', body: { think: true, actor: 'operator' } })
    expect(calls[1]).toEqual({ url: '/api/tasks/t1/easy', body: { marked: false, actor: 'operator' } })
    expect(tasks()[0]!.think_at).toBeTruthy()
    expect(tasks()[0]!.easy_at).toBe('')

    // Now move from Think -> Ready: clears think and marks #easy
    calls.length = 0
    const afterThink = setupDrops(tasks(), 'my', () => 'todo:readiness:think')
    afterThink.drops.handleDrop('t1', 'todo:readiness:ready')
    await waitFor(() => expect(afterThink.calls).toHaveLength(2))
    expect(afterThink.calls[0]).toMatchObject({ url: '/api/tasks/t1/update', body: { think: false, actor: 'operator' } })
    expect(afterThink.calls[1]).toEqual({ url: '/api/tasks/t1/easy', body: { marked: true, actor: 'operator' } })
    expect(afterThink.tasks()[0]!.think_at).toBe('')
    expect(afterThink.tasks()[0]!.easy_at).toBeTruthy()
  })

  it('posts /agent-move on Agent board substage drops without overwriting My board task.status', async () => {
    const { drops, calls, tasks } = setupDrops(
      [{
        id: 'ag1',
        title: 'Build parser',
        status: 'todo',
        position: '10',
        agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }),
      }],
      'agent',
      (t) => `doing:sub:${t.agent_state?.agent_substage || 'working'}`,
    )
    drops.handleDrop('ag1', 'doing:sub:verifying')
    await waitFor(() => expect(calls).toHaveLength(2))
    expect(calls[0]).toEqual({
      url: '/api/tasks/ag1/update',
      body: { position: '10', actor: 'operator' },
    })
    expect(calls[1]?.url).toBe('/api/tasks/ag1/agent-move')
    expect(calls[1]?.body).toMatchObject({
      agent_status: 'doing',
      agent_substage: 'verifying',
      ball: 'critic',
      actor: 'operator',
    })
    // My board status stays untouched at 'todo'
    expect(tasks()[0]!.status).toBe('todo')
    expect(tasks()[0]!.agent_state?.agent_substage).toBe('verifying')
  })

  it.each([
    ['review:sub:to_launch', 'to_launch'],
    ['review:sub:doing_blocked', 'doing_blocked'],
    ['review:sub:to_accept', 'to_accept'],
    // The whole Review column: a card that was being worked on is blocked.
    ['review', 'doing_blocked'],
  ])('posts the canonical Review stage for a drop on %s', async (target, stage) => {
    const { drops, calls, tasks } = setupDrops(
      [{
        id: 'ag2',
        title: 'Pin for projects',
        status: 'todo',
        position: '10',
        agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }),
      }],
      'agent',
      () => 'doing',
    )
    drops.handleDrop('ag2', target)
    await waitFor(() => expect(calls).toHaveLength(2))
    expect(calls[1]?.url).toBe('/api/tasks/ag2/agent-move')
    expect(calls[1]?.body).toMatchObject({ agent_status: 'review', agent_substage: stage, actor: 'operator' })
    // No ball is named into Review: the server keeps the open submission.
    expect(calls[1]?.body).not.toHaveProperty('ball')
    expect(tasks()[0]!.status).toBe('todo')
    expect(tasks()[0]!.agent_state).toMatchObject({ agent_status: 'review', agent_substage: stage, ball: 'operator' })
  })

  it('writes only the order when a card is put elsewhere in its own Review subcolumn', async () => {
    const state = makeAgentState({ agent_status: 'review', agent_substage: 'to_accept', ball: 'operator', submission_id: 'sub_keep', seq: 4 })
    const { drops, calls, tasks } = setupDrops(
      [
        { id: 'r1', title: 'First delivery', status: 'todo', position: '10', agent_state: state },
        { id: 'r2', title: 'Second delivery', status: 'todo', position: '20', agent_state: state },
      ],
      'agent',
      () => 'review:sub:to_accept',
    )
    drops.handleDrop('r2', 'review:sub:to_accept', undefined, 'r1')
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(calls[0]).toEqual({ url: '/api/tasks/r2/update', body: { position: '5', actor: 'operator' } })
    // No agent move: the submission and its place in Review stay as they were.
    await new Promise((resolve) => setTimeout(resolve, 20))
    expect(calls.filter((c) => c.url.endsWith('/agent-move'))).toEqual([])
    expect(tasks().find((t) => t.id === 'r2')?.agent_state).toEqual(state)

    // The same card dropped on the whole Review column: still only the order.
    calls.length = 0
    drops.handleDrop('r1', 'review')
    await new Promise((resolve) => setTimeout(resolve, 20))
    expect(calls.filter((c) => c.url.endsWith('/agent-move'))).toEqual([])
  })

  it('moves a whole column into Review with each card on its own stage', async () => {
    const { drops, calls, tasks } = setupDrops(
      [
        { id: 'w1', title: 'Working', status: 'todo', position: '10', agent_state: makeAgentState({ agent_status: 'doing' }) },
        { id: 'w2', title: 'Reported', status: 'todo', position: '20', agent_done_at: '2026-12-14T10:00:00', agent_state: makeAgentState({ agent_status: 'doing' }) },
      ],
      'agent',
      () => 'doing',
    )
    await drops.handleBulkMove('doing', 'review')
    const moves = calls.filter((c) => c.url.endsWith('/agent-move')).map((c) => [c.url, c.body.agent_substage])
    expect(moves).toEqual([
      ['/api/tasks/w1/agent-move', 'doing_blocked'],
      ['/api/tasks/w2/agent-move', 'to_accept'],
    ])
    expect(tasks().map((t) => t.agent_state?.agent_substage)).toEqual(['doing_blocked', 'to_accept'])
  })
})

describe('TasksKanban 4D component integration', () => {
  it('switches My board <-> Agent board, filters origins, shows Internal · N, expands fractal columns, and retires 5-col', async () => {
    const tasks: TaskRow[] = [
      {
        id: 'tk_human_p1',
        project: 'harbor',
        title: 'Human P1 task',
        status: 'todo',
        priority: 'p1',
        origin: 'human',
        effective_origin: 'human',
        effective_human_attention: 'may_need',
        agent_state: makeAgentState({
          agent_status: 'doing',
          agent_substage: 'working',
          owner_agent: 'ag-7e7e0006',
          role: 'working',
        }),
      },
      {
        id: 'tk_internal',
        project: 'harbor',
        title: 'Internal refactor',
        status: 'agent',
        origin: 'agent',
        effective_origin: 'agent',
        effective_human_attention: 'internal',
        agent_state: makeAgentState({
          agent_status: 'doing',
          agent_substage: 'verifying',
          owner_agent: 'ag-3c3c0002',
          role: 'reviewing',
        }),
      },
      {
        id: 'tk_review_clarify',
        project: 'harbor',
        title: 'Clarify API shape',
        status: 'doing',
        origin: 'human',
        effective_origin: 'human',
        effective_human_attention: 'critical',
        agent_state: makeAgentState({
          agent_status: 'review',
          agent_substage: 'clarify',
          ball: 'operator',
        }),
      },
    ]
    renderBoard(tasks)

    // Toolbar shows My board | Agent board and Columns | Swim lanes (no 5-col)
    expect(await screen.findByText('Human P1 task')).toBeInTheDocument()
    const viewGroup = screen.getByRole('radiogroup', { name: 'Board view' })
    expect(within(viewGroup).getByRole('radio', { name: 'Columns' })).toBeChecked()
    expect(within(viewGroup).getByRole('radio', { name: 'Swim lanes' })).toBeInTheDocument()
    expect(within(viewGroup).queryByRole('radio', { name: /5-col/i })).toBeNull()

    // Internal agent task is hidden from My board; Human P1 card shows indigo dot + mono owner·role
    expect(screen.queryByText('Internal refactor')).toBeNull()
    expect(screen.getByText('ag-7e7e · working')).toBeInTheDocument()

    // Fractal columns start collapsed; Doing on My board is NOT expandable
    expect(screen.getByRole('button', { name: 'Expand To do subcolumns' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Expand Doing subcolumns' })).toBeNull()

    // Expand To do -> P1 · P2 · P3, then flip to Readiness -> Ready · Needs answer · Think
    fireEvent.click(screen.getByRole('button', { name: 'Expand To do subcolumns' }))
    expect(screen.getByLabelText('To do · P1 column')).toBeInTheDocument()
    expect(screen.getByLabelText('To do · P2 column')).toBeInTheDocument()
    expect(screen.getByLabelText('To do · P3 column')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Readiness' }))
    expect(screen.getByLabelText('To do · Ready column')).toBeInTheDocument()
    expect(screen.getByLabelText('To do · Needs answer column')).toBeInTheDocument()
    expect(screen.getByLabelText('To do · Think column')).toBeInTheDocument()

    // Collapse To do back to a single column
    fireEvent.click(screen.getByRole('button', { name: 'Collapse To do subcolumns' }))
    expect(screen.getByLabelText('To do column')).toBeInTheDocument()

    // Switch to Agent board: Internal · 1 badge & All | Human | Agent filter appear
    const layerGroup = screen.getByRole('radiogroup', { name: 'Board layer' })
    fireEvent.click(within(layerGroup).getByRole('radio', { name: 'Agent board' }))
    expect(await screen.findByText('Internal · 1')).toBeInTheDocument()
    expect(screen.getByText('Internal refactor')).toBeInTheDocument()

    // Filter by Human -> hides Internal refactor; filter by Agent -> shows only Internal refactor
    const originGroup = screen.getByRole('radiogroup', { name: 'Task origin' })
    fireEvent.click(within(originGroup).getByRole('radio', { name: 'Human' }))
    expect(screen.queryByText('Internal refactor')).toBeNull()
    expect(screen.getByText('Human P1 task')).toBeInTheDocument()

    fireEvent.click(within(originGroup).getByRole('radio', { name: 'All' }))

    // On Agent board, Doing expands into Working · Verifying · Integrating (no Waiting!)
    const doingSubs = buildFractalColumns({
      layer: 'agent',
      hiddenCols: {},
      expandedCols: { doing: true, review: true },
      todoAxis: 'queue',
    })
    expect(doingSubs.filter((c) => c.macroKey === 'doing').map((c) => c.subLabel)).toEqual([
      'Working',
      'Verifying',
      'Integrating',
    ])
    expect(doingSubs.filter((c) => c.macroKey === 'review').map((c) => [c.subLabel, c.directionHint])).toEqual([
      ['To launch', '→ Doing'],
      ['Doing (blocked)', '→ Doing'],
      ['To accept', '→ Done'],
    ])

    // Collapsed Review on Agent board links to the Control Center of the board's project
    expect(screen.getByRole('link', { name: 'Control Center →' })).toHaveAttribute('href', '/handover?project=harbor')
  })

  it('expands Agent board Review into To launch · Doing (blocked) · To accept, critical first, and caps clean deliveries', async () => {
    const review = (id: string, title: string, sub: TaskAgentStateView['agent_substage'], attention: TaskRow['effective_human_attention'], position: string): TaskRow => ({
      id, title, project: 'harbor', status: 'todo', position, origin: 'agent', effective_origin: 'agent',
      effective_human_attention: attention,
      agent_state: makeAgentState({ agent_status: 'review', agent_substage: sub, ball: 'operator' }),
    })
    renderBoard([
      review('tk_launch_may', 'Launch may need', 'to_launch', 'may_need', '10'),
      review('tk_launch_crit', 'Launch critical', 'clarify', 'critical', '20'),
      review('tk_blocked', 'Blocked mid-work', 'doing_blocked', 'critical', '30'),
      review('tk_accept_int', 'Accept internal', 'ready_to_close', 'internal', '40'),
      review('tk_accept_crit', 'Accept critical', 'to_accept', 'critical', '50'),
    ])
    const layerGroup = await screen.findByRole('radiogroup', { name: 'Board layer' })
    fireEvent.click(within(layerGroup).getByRole('radio', { name: 'Agent board' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Expand Review subcolumns' }))

    const launch = screen.getByLabelText('Review · To launch column')
    const blocked = screen.getByLabelText('Review · Doing (blocked) column')
    const accept = screen.getByLabelText('Review · To accept column')
    const titles = (col: HTMLElement) => Array.from(col.querySelectorAll('[data-task-id]')).map((el) => el.getAttribute('data-task-id'))
    // The old `clarify` lands in To launch, and the critical card is first there.
    expect(titles(launch)).toEqual(['tk_launch_crit', 'tk_launch_may'])
    expect(titles(blocked)).toEqual(['tk_blocked'])
    expect(titles(accept)).toEqual(['tk_accept_crit', 'tk_accept_int'])
    const runs = (col: HTMLElement) => Array.from(col.querySelectorAll('[data-attention-divider]')).map((el) => el.getAttribute('data-attention-divider'))
    expect(runs(launch)).toEqual(['critical', 'may_need'])
    expect(runs(accept)).toEqual(['critical', 'internal'])
    // The link to the Control Center stays under the deliveries.
    expect(within(accept).getByRole('link', { name: 'Control Center →' })).toHaveAttribute('href', '/handover?project=harbor')
  })

  it('keeps each attention level one run in To accept: open leftovers, clean deliveries and a mixed stack', async () => {
    const accept = (id: string, attention: TaskRow['effective_human_attention'], position: string, extra: Partial<TaskRow> = {}): TaskRow => ({
      id, title: id, project: 'harbor', status: 'todo', position, origin: 'agent', effective_origin: 'agent',
      effective_human_attention: attention,
      agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_accept', ball: 'operator' }),
      ...extra,
    })
    const leftover = [{
      item_id: 'i1', submission_id: 's1', position: 1, item_kind: 'leftover' as const, text: 'Follow-up',
      status: 'open' as const, resolution: '' as const, spawned_task_id: '', comment: '',
    }]
    renderBoard([
      accept('tk_may_clean', 'may_need', '10'),
      accept('tk_int_leftover', 'internal', '20', { open_items: leftover }),
      accept('tk_int_clean', 'internal', '30'),
      // One stack: an internal head with a critical step behind it.
      accept('tk_head', 'internal', '40', { stack_id: 'stk' }),
      accept('tk_tail', 'critical', '50', { stack_id: 'stk' }),
      accept('tk_crit', 'critical', '60'),
    ])
    const layerGroup = await screen.findByRole('radiogroup', { name: 'Board layer' })
    fireEvent.click(within(layerGroup).getByRole('radio', { name: 'Agent board' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Expand Review subcolumns' }))
    const col = screen.getByLabelText('Review · To accept column')
    const cards = () => Array.from(col.querySelectorAll('[data-task-id]')).map((el) => el.getAttribute('data-task-id'))
    const dividers = () => Array.from(col.querySelectorAll('[data-attention-divider]'))
    const levels = () => dividers().map((el) => el.getAttribute('data-attention-divider'))
    // Capped (the other columns are empty): what needs a decision stays, the two
    // clean deliveries are left out, and the stack is kept whole under its head.
    expect(cards()).toEqual(['tk_crit', 'tk_int_leftover', 'tk_head'])
    expect(levels()).toEqual(['critical', 'internal'])
    expect(dividers().map((el) => el.textContent)).toEqual(['Critical1', 'Internal2'])

    fireEvent.click(within(col).getByRole('button', { name: '+ 2 to accept · show all' }))
    expect(cards()).toEqual(['tk_crit', 'tk_may_clean', 'tk_int_leftover', 'tk_int_clean', 'tk_head'])
    expect(levels()).toEqual(['critical', 'may_need', 'internal'])
    // Each count is the cards shown under its divider; the stack counts once, at its head's level.
    expect(dividers().map((el) => el.textContent)).toEqual(['Critical1', 'May need attention1', 'Internal3'])
  })

  it('opens the task window on Review or Task Thread from the layer dot, and on Task card from the card', async () => {
    renderBoard([
      {
        id: 'tk_waits', project: 'harbor', title: 'Waits on the operator', status: 'todo', origin: 'human',
        agent_state: makeAgentState({ agent_status: 'review', agent_substage: 'to_launch', ball: 'operator' }),
      },
      {
        id: 'tk_runs', project: 'harbor', title: 'Being built', status: 'todo', origin: 'human',
        agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }),
      },
    ])
    // The window reads the request and removes it, so what was asked is taken from the write itself.
    const asked = vi.spyOn(Storage.prototype, 'setItem')
    const requests = () => asked.mock.calls.filter(([key]) => key === TASK_WINDOW_INITIAL_TAB_KEY).map(([, value]) => value)
    const openTab = async (taskId: string) => {
      await screen.findByRole('dialog')
      await waitFor(() => expect(document.querySelector(`[data-window="${taskId}"]`)).not.toBeNull())
      return document.querySelector(`[data-window="${taskId}"]`)!.getAttribute('data-tab')
    }

    fireEvent.click(await screen.findByRole('button', { name: 'Open the review: Waits on the operator' }))
    expect(requests()).toEqual(['tk_waits:review'])
    // The dot opened the task window on Review; the click did not reach the card as well.
    expect(await openTab('tk_waits')).toBe('review')
    expect(sessionStorage.getItem(TASK_WINDOW_INITIAL_TAB_KEY)).toBeNull()

    cleanup()
    sessionStorage.clear()
    renderBoard([
      {
        id: 'tk_runs', project: 'harbor', title: 'Being built', status: 'todo', origin: 'human',
        agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }),
      },
    ])
    fireEvent.click(await screen.findByRole('button', { name: 'Open the Task Thread: Being built' }))
    expect(requests()).toEqual(['tk_waits:review', 'tk_runs:history'])
    expect(await openTab('tk_runs')).toBe('history')

    cleanup()
    renderBoard([
      {
        id: 'tk_runs', project: 'harbor', title: 'Being built', status: 'todo', origin: 'human',
        agent_state: makeAgentState({ agent_status: 'doing', agent_substage: 'working' }),
      },
    ])
    // A request left for this task is dropped when the card itself is clicked: the window opens on Task card.
    sessionStorage.setItem(TASK_WINDOW_INITIAL_TAB_KEY, 'tk_runs:history')
    fireEvent.click(await screen.findByRole('button', { name: 'Edit task: Being built' }))
    expect(sessionStorage.getItem(TASK_WINDOW_INITIAL_TAB_KEY)).toBeNull()
    expect(await openTab('tk_runs')).toBe('card')
    asked.mockRestore()
  })

  it('defaults new tasks to P2 in TaskAddModal while preserving legacy med priority untouched', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({})))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <TaskAddModal projectCode="harbor" initialStatus="todo" onClose={() => {}} onSaved={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    const group = screen.getByRole('radiogroup', { name: 'Queue' })
    expect(within(group).getByRole('radio', { name: 'P2' })).toBeChecked()
    expect(within(group).getByRole('radio', { name: 'P1' })).toBeInTheDocument()
    expect(within(group).getByRole('radio', { name: 'P3' })).toBeInTheDocument()
  })
})

describe('the team on a task and its subtasks', () => {
  const agent = (slot: string, more: Partial<TaskParticipantView> = {}): TaskParticipantView => ({
    agent_id: `cc-${slot.padEnd(8, '0').slice(0, 8)}`, slot, role: 'working', substage: 'working', active: true, ...more,
  })

  it('names up to two agents, counts more, shows the highest critic round and leaves out who left', () => {
    expect(teamCaption({})).toBe('')
    expect(teamCaption({ participants: null })).toBe('')
    expect(teamCaption({ participants: [agent('backend'), agent('frontend', { critic_round: 2 })] })).toBe('backend + frontend · R2')
    expect(teamCaption({ participants: [agent('backend'), agent('frontend'), agent('critic')] })).toBe('backend +2')
    expect(teamCaption({ participants: [agent('backend', { active: false, critic_round: 3 }), agent('', { agent_id: 'cc-a1b2c3d4' })] })).toBe('cc-a1b2')
  })

  it('keeps the one-owner caption for one agent and names the team in the dot for several', () => {
    const task: TaskRow = { id: 'tk_a', status: 'todo', agent_state: makeAgentState() }
    const before = secondLayerMark(task, 'my')
    expect(secondLayerMark({ ...task, part_of: '', subtasks_summary: null, participants: [] }, 'my')).toEqual(before)
    const mark = secondLayerMark({ ...task, participants: [agent('backend', { branch: 'feat/menu', sha: 'abcdef1234567' }), agent('frontend')] }, 'my')
    expect(mark?.mono).toBe('backend + frontend')
    expect(mark?.tooltip).toContain('feat/menu @ abcdef123')
  })

  it('names the agent at work, not the stored owner who left the task', () => {
    const gone = agent('backend', { agent_id: 'cc-aaaaaaaa', active: false })
    const state = makeAgentState({ owner_agent: 'cc-aaaaaaaa', role: 'working' })
    const mark = secondLayerMark({ id: 'tk_b', status: 'todo', agent_state: state, participants: [gone, agent('backend', { agent_id: 'cc-bbbbbbbb', critic_round: 2 })] }, 'my')!
    expect(mark.mono).toBe('backend · working · R2')
    expect(mark.tooltip).toContain('backend (cc-bbbb)')
    expect(mark.tooltip).not.toContain('cc-aaaa')
    const nobody = secondLayerMark({ id: 'tk_b', status: 'todo', agent_state: state, participants: [gone] }, 'my')!
    expect(`${nobody.mono}\n${nobody.tooltip}`).not.toContain('cc-aaaa')
    // The same agent back in another place is at work; an owner the list does not name stays.
    expect(ownerNow({ participants: [gone, agent('critic', { agent_id: 'cc-aaaaaaaa' })] }, 'cc-aaaaaaaa')).toBe('cc-aaaaaaaa')
    expect(ownerNow({ participants: [agent('critic')] }, 'cc-aaaaaaaa')).toBe('cc-aaaaaaaa')
    expect(ownerNow({}, 'cc-aaaaaaaa')).toBe('cc-aaaaaaaa')
  })

  const parent: TaskRow = {
    id: 'tk_0000c001', project: 'harbor', title: 'Parent work', status: 'todo', origin: 'human', agent_state: makeAgentState(),
    subtasks_summary: { total: 3, done: 2, active: 1 }, participants: [agent('backend'), agent('frontend', { critic_round: 2 })],
  }
  const child: TaskRow = {
    id: 'tk_0000c002', project: 'harbor', title: 'Child work', status: 'agent', effective_origin: 'agent', effective_human_attention: 'internal',
    agent_state: makeAgentState(), part_of: 'tk_0000c001',
  }
  const plain: TaskRow = { id: 'tk_0000c003', project: 'harbor', title: 'Plain work', status: 'todo', origin: 'human' }
  const cardOf = (id: string) => document.querySelector<HTMLElement>(`[data-task-id="${id}"]`)!

  it('My board shows the progress on the parent and keeps an internal subtask off', async () => {
    renderBoard([parent, child, plain])
    await screen.findByText('Parent work')
    expect(cardOf(parent.id).querySelector('[data-subtasks]')).toHaveTextContent('2/3')
    expect(cardOf(child.id)).toBeNull()
    for (const mark of ['[data-subtasks]', '[data-team]', '[data-part-of]']) expect(cardOf(plain.id).querySelector(mark)).toBeNull()
    expect(screen.getByRole('link', { name: 'Control Center' })).toHaveAttribute('href', '/handover?project=harbor')
  })

  it('Agent board names the team, and the chip of the parent opens the parent', async () => {
    localStorage.setItem('sp-kanban-layer:harbor', 'agent')
    renderBoard([parent, child, plain])
    await screen.findByText('Child work')
    expect(cardOf(parent.id).querySelector('[data-team]')).toHaveTextContent('backend + frontend · R2')
    fireEvent.click(within(cardOf(child.id)).getByRole('button', { name: '↳ tk_0000c001' }))
    await waitFor(() => expect(document.querySelector('[data-window="tk_0000c001"]')).toBeTruthy())
  })

  it('an archived internal subtask stays off My board too', async () => {
    localStorage.setItem('sp-kanban-strips:harbor', JSON.stringify({}))
    renderBoard([plain, { ...child, archived_at: '2026-12-20T10:00:00' }, { ...plain, id: 'tk_0000c004', title: 'Old plain', archived_at: '2026-12-20T10:00:00' }])
    await screen.findByText('Plain work')
    fireEvent.click(screen.getByRole('button', { name: /Archived/ }))
    expect(await screen.findByText('Old plain')).toBeInTheDocument()
    expect(screen.queryByText('Child work')).toBeNull()
  })

  it('a board of several projects links to the Control Center of all of them', async () => {
    stubBoardFetch([plain])
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter>
        <TasksKanban projectCode="harbor" board={{ id: 'kb_1', name: 'Both', projects: ['harbor', 'quay'] } as never} />
      </MemoryRouter></QueryClientProvider>,
    )
    expect(await screen.findByRole('link', { name: 'Control Center' })).toHaveAttribute('href', '/handover')
  })

  it('opens the parent over an edit that is not saved, and Back finds the edit', async () => {
    localStorage.setItem('sp-kanban-layer:harbor', 'agent')
    renderBoard([parent, child])
    fireEvent.click(await screen.findByRole('button', { name: 'Edit task: Child work' }))
    fireEvent.change(await screen.findByDisplayValue('Child work'), { target: { value: 'Child work, edited' } })
    fireEvent.click(within(document.querySelector<HTMLElement>('[data-window] [data-task-team]')!).getByRole('button', { name: parent.id }))
    await waitFor(() => expect(document.querySelector(`[data-window="${parent.id}"]`)).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: `Back to ${child.id}` }))
    expect(document.querySelector(`[data-window="${child.id}"]`)).toBeTruthy()
    expect(screen.getByDisplayValue('Child work, edited')).toBeVisible()
  })

  it('goes A → B → A by links and back to B with the edit of B still there', async () => {
    const a: TaskRow = { id: 'tk_0000d001', project: 'harbor', title: 'Task A', status: 'todo', origin: 'human' }
    const b: TaskRow = { id: 'tk_0000d002', project: 'harbor', title: 'Task B', status: 'todo', origin: 'human' }
    stubBoardFetch([a, b])
    const rest = globalThis.fetch
    const links = [{ id: 'tl_1', kind: 'relates', from_id: a.id, to_id: b.id, from: a, to: b }]
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (/^\/api\/tasks\/tk_0000d00[12]\/links$/.test(url)) return Response.json({ links })
      const row = [a, b].find((x) => url === `/api/tasks/${x.id}`)
      return row ? Response.json({ metadata: row, turns: [], description: '' }) : rest(url, init)
    }))
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter>
        <TasksKanban projectCode="harbor" />
      </MemoryRouter></QueryClientProvider>,
    )
    const shown = (id: string) => waitFor(() => { const el = document.querySelector<HTMLElement>(`[data-window="${id}"]`); expect(el).toBeTruthy(); return el! })
    fireEvent.click(await screen.findByRole('button', { name: 'Edit task: Task A' }))
    fireEvent.click(await within(await shown(a.id)).findByRole('button', { name: 'Task B' }))
    const second = await shown(b.id)
    fireEvent.change(await within(second).findByDisplayValue('Task B'), { target: { value: 'Task B, edited' } })
    fireEvent.click(await within(second).findByRole('button', { name: 'Task A' }))
    await shown(a.id)
    fireEvent.click(within(await shown(a.id)).getByRole('button', { name: 'Task B' }))
    expect(within(await shown(b.id)).getByDisplayValue('Task B, edited')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: `Back to ${a.id}` }))
    await shown(a.id)
  })
})
