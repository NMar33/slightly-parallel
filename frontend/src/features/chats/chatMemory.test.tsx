import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ChatReader } from '../agents/chatReader'
import { ChatFragmentEntry } from '../handover/ChatFragmentEntry'
import { DeskProvider, useDeskState, type Desk } from '../handover/desk'
import { threadKey, type ChatFragmentEntryView } from '../handover/contract'
import {
  AGENT_INTERPRETATION_DISCLAIMER,
  formatTurnsRange,
  isMarkupLine,
  parseInheritedSpec,
  parsePrefixedIds,
  parseTurnsInput,
  stripChatMarkup,
  type ChatFragmentView,
  type ChatLineageResponse,
  type ChatMemoryResponse,
  type ChatMemoryStateView,
} from './chatMarkup'
import { SETTINGS_CHANNEL } from '../../lib/settings'
import { ChatMemoryModeControl, ChatMemoryPanel, ChatMemoryPill, ProjectMemorySwitch } from './ChatMemoryPanel'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('chatMarkup helpers', () => {
  it('strips standalone #u/#m/#a lines outside fenced code blocks only', () => {
    const raw = [
      '#u(<4; 1,19)',
      '#m(msg_ab12cd; 3; 1,40)',
      '',
      'Synthetic answer paragraph one.',
      '',
      '```text',
      '#u(3; 1)',
      '#a(2; 2)',
      '```',
      '',
      '~~~markdown',
      '#m(4)',
      '~~~',
      '',
      '# Normal heading stays',
      '#a(3; 1; 2,5,40)',
    ].join('\n')

    const clean = stripChatMarkup(raw)
    expect(clean).not.toContain('#u(<4; 1,19)')
    expect(clean).not.toContain('#m(msg_ab12cd; 3; 1,40)')
    expect(clean).not.toContain('#a(3; 1; 2,5,40)')
    expect(clean).toContain('Synthetic answer paragraph one.')
    expect(clean).toContain('#u(3; 1)')
    expect(clean).toContain('#a(2; 2)')
    expect(clean).toContain('#m(4)')
    expect(clean).toContain('# Normal heading stays')
  })

  it('leaves invalid markup lines (#u(0; 1), #a(3; 0)) untouched to match backend core', () => {
    expect(isMarkupLine('#u(0)')).toBe(true)
    expect(isMarkupLine('#a(3; 0,40)')).toBe(true)
    expect(isMarkupLine('#u(0; 1)')).toBe(false)
    expect(isMarkupLine('#a(3; 0)')).toBe(false)
    expect(isMarkupLine('#a(3; 0,1,10)')).toBe(false)

    const raw = ['#u(0; 1)', '#a(3; 0)', '#u(0)', 'Kept reply body.'].join('\n')
    const clean = stripChatMarkup(raw)
    expect(clean).toContain('#u(0; 1)')
    expect(clean).toContain('#a(3; 0)')
    expect(clean).not.toContain('#u(0)\n')
    expect(clean).toContain('Kept reply body.')
  })

  it('parses and formats turn ranges and prefixed IDs and rejects unsafe integers', () => {
    expect(parseTurnsInput('12-14, 16')).toEqual([12, 13, 14, 16])
    expect(parseTurnsInput('12–13 15')).toEqual([12, 13, 15])
    expect(parseTurnsInput('5-2')).toBeNull()
    expect(parseTurnsInput('abc')).toBeNull()
    expect(parseTurnsInput('9007199254740992')).toBeNull()
    expect(parseTurnsInput('9007199254740992-9007199254740992')).toBeNull()
    expect(parseTurnsInput('9007199254740991-9007199254740991')).toBeNull()
    expect(formatTurnsRange([16, 12, 13, 14])).toBe('12–14, 16')
    expect(parsePrefixedIds('cr_alpha1, bad_domain, cr_beta2', 'cr_')).toEqual({
      ids: ['cr_alpha1', 'cr_beta2'],
      invalid: ['bad_domain'],
    })
  })

  it('parses inherited_from specs (<chat> and <chat>:<turn>) and rejects invalid or conflicting tokens', () => {
    expect(parseInheritedSpec('synth-parent-01')).toEqual({
      parents: [{ chat: 'synth-parent-01' }],
      error: null,
    })
    expect(parseInheritedSpec('synth-parent-01:12 synth-parent-02')).toEqual({
      parents: [
        { chat: 'synth-parent-01', up_to_turn: 12 },
        { chat: 'synth-parent-02' },
      ],
      error: null,
    })
    expect(parseInheritedSpec('synth-parent-01:5, synth-parent-01:5')).toEqual({
      parents: [{ chat: 'synth-parent-01', up_to_turn: 5 }],
      error: null,
    })
    expect(parseInheritedSpec('   ').error).toBe('empty')
    expect(parseInheritedSpec('synth-parent-01:0').error).toBe('invalid_turn')
    expect(parseInheritedSpec('synth-parent-01:-3').error).toBe('invalid_turn')
    expect(parseInheritedSpec('synth-parent-01:abc').error).toBe('invalid_turn')
    expect(parseInheritedSpec('../escape').error).toBe('invalid_chat')
    expect(parseInheritedSpec('synth-parent-01:5 synth-parent-01:12').error).toBe('conflicting_duplicate')
  })
})

describe('ChatReader markup stripping and fragment dividers', () => {
  it('hides #u/#a lines in agent replies, keeps operator pasted #u lines, and folds fragments', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const session = {
      id: 'ses_demo01',
      created_date: '2612-17',
      start_time: '10:00',
      end_time: '10:15',
      duration_min: 15,
      turns_n: 2,
      l1: 'Synthetic session',
    }
    const fragments: ChatFragmentView[] = [{
      id: 'fr_01',
      topic: 'tp_01',
      turns: [1, 2],
      importance: 3,
      importance_effective: 4,
      operator_tags: ['vision'],
      tasks: ['tk_demo0001'],
      cores: ['cr_demo0001'],
      created_at: '2026-12-17T10:15:00',
      tokens_est: 240,
      log: 'Investigated synthetic parser boundaries and turn folding behavior.',
    }]
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/sessions/turns')) {
        return Response.json({
          turns: {
            ses_demo01: [
              {
                n: 1,
                at: '10:01',
                user: 'Operator pasted example:\n#u(3; 1)\nDoes copy-paste stay intact?',
                agent: '#u(3; 1)\n\nVisible synthetic reply one.\n\n#a(2; 1)',
              },
              {
                n: 2,
                at: '10:05',
                user: 'Second synthetic user turn.',
                agent: 'Visible synthetic reply two.',
              },
            ],
          },
        })
      }
      return Response.json({})
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatReader
            sessions={[session]}
            fragments={fragments}
            onOpenLens={() => {}}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        expect(screen.getByText(/Visible synthetic reply one/)).toBeInTheDocument()
      })
      // User pasted #u(3; 1) stays untouched; agent's #a(2; 1) is stripped.
      expect(screen.getByText(/Does copy-paste stay intact/)).toBeInTheDocument()
      expect(container.textContent).toContain('#u(3; 1)')
      expect(container.textContent).not.toContain('#a(2; 1)')

      // Fragment divider renders once and collapses turns inside fr_01.
      const divider = container.querySelector('[data-fragment-divider="fr_01"]')
      expect(divider).not.toBeNull()
      expect(divider?.textContent).toContain('Investigated synthetic parser boundaries')

      const toggle = container.querySelector('[data-fragment-toggle="fr_01"]') as HTMLButtonElement
      fireEvent.click(toggle)
      expect(screen.queryByText(/Visible synthetic reply one/)).not.toBeInTheDocument()
      expect(screen.queryByText(/Second synthetic user turn/)).not.toBeInTheDocument()

      fireEvent.click(toggle)
      expect(screen.getByText(/Visible synthetic reply one/)).toBeInTheDocument()
    } finally {
      unmount()
      client.clear()
    }
  })
})

describe('ChatMemoryPanel', () => {
  const baseMemory: ChatMemoryResponse = {
    project: 'DEMO',
    agent_id: 'ag-demo01',
    coverage: {
      total_turns: 6,
      unmarked_turns: [6],
      unfragmented_turns: [5, 6],
      skipped_turns: [3],
    },
    topics: [{
      id: 'tp_01',
      created_at: '2026-12-17T10:00:00',
      tasks: ['tk_demo0001'],
      cores: ['cr_demo0001'],
      fragment_ids: ['fr_01'],
    }],
    fragments: [{
      id: 'fr_01',
      topic: 'tp_01',
      turns: [1, 2],
      importance: 3,
      importance_effective: 4,
      operator_tags: ['vision'],
      tasks: ['tk_demo0001'],
      cores: ['cr_demo0001'],
      created_at: '2026-12-17T10:10:00',
      tokens_est: 520,
      log: 'Compared synthetic slot locking approaches across two helper modules.',
    }],
  }

  it('switches depth log -> quotes -> highlights, expands items and work disclaimer, and patches fragment', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const patchedBodies: unknown[] = []
    const jumpedTurns: number[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        patchedBodies.push(body)
        return Response.json({
          ...baseMemory.fragments[0],
          weight_override: body.weight_override,
          cores: ['cr_demo0001', 'cr_demo0002'],
        })
      }
      if (url.includes('expand=fr_01%2Fwork')) {
        return Response.json({
          ...baseMemory,
          expanded: {
            'fr_01/work': {
              addr: 'fr_01/work',
              disclaimer: AGENT_INTERPRETATION_DISCLAIMER,
              desc: 'Locking call sites in synthetic storage module.',
              where: ['backend/backend/demo_store.py — lock_slot()'],
              findings: ['Timeout branch left stale handle open before retry.'],
              tokens_est: 180,
            },
          },
        })
      }
      if (url.includes('expand=2%2Fa')) {
        return Response.json({
          ...baseMemory,
          expanded: {
            '2/a': {
              addr: '2/a',
              turn: 2,
              side: 'a',
              text: 'Complete unabridged synthetic agent answer for turn two.',
              tokens_est: 410,
            },
          },
        })
      }
      if (url.includes('depth=highlights')) {
        return Response.json({
          ...baseMemory,
          fragments: [{
            ...baseMemory.fragments[0]!,
            highlights: {
              messages: [
                {
                  addr: '1/u',
                  turn: 1,
                  side: 'u',
                  weight: 4,
                  operator_tags: ['vision'],
                  full: true,
                  shown_tokens: 24,
                  total_tokens: 24,
                  quotes: ['Keep locking atomic across helper and server.'],
                  full_text: 'Keep locking atomic across helper and server.',
                },
                {
                  addr: '2/a',
                  turn: 2,
                  side: 'a',
                  weight: 3,
                  full: false,
                  shown_tokens: 45,
                  total_tokens: 410,
                  quotes: ['Proposed shared lock path for atomic writes.'],
                },
              ],
              work: {
                addr: 'fr_01/work',
                desc: 'Locking call sites in synthetic storage module.',
                files: ['backend/backend/demo_store.py'],
                tokens_est: 180,
              },
            },
          }],
        })
      }
      if (url.includes('depth=quotes')) {
        return Response.json({
          ...baseMemory,
          fragments: [{
            ...baseMemory.fragments[0]!,
            quotes: [{
              addr: '1/u',
              turn: 1,
              side: 'u',
              weight: 4,
              quotes: ['Keep locking atomic across helper and server.'],
              paired_context: {
                direction: '<',
                addr: '0/a',
                quotes: ['Previous proposal excerpt'],
                question_tail: 'Should both writers share one lock?',
                total_tokens: 300,
              },
            }],
          }],
        })
      }
      return Response.json(baseMemory)
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatMemoryPanel
            agentId="ag-demo01"
            project="DEMO"
            onJumpToTurn={(turn) => jumpedTurns.push(turn)}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        expect(screen.getByText(/Compared synthetic slot locking/)).toBeInTheDocument()
      })
      // No legacy L1-L4 labels or domains terminology anywhere in the rendered UI.
      expect(container.textContent).not.toMatch(/\bL[1-4]\b/)
      expect(container.textContent).not.toMatch(/\bdomains?\b/i)
      expect(container.querySelector('[data-memory-coverage]')?.textContent).toContain('2')

      // Switch to Key quotes.
      fireEvent.click(screen.getByRole('tab', { name: 'Key quotes' }))
      await waitFor(() => {
        expect(screen.getByText('Keep locking atomic across helper and server.')).toBeInTheDocument()
        expect(screen.getByText('Should both writers share one lock?')).toBeInTheDocument()
      })

      // Switch to Highlights, expand message 2/a and work fr_01/work.
      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      await waitFor(() => {
        expect(container.querySelector('[data-full-badge]')).not.toBeNull()
        expect(container.querySelector('[data-work-block="fr_01/work"]')).not.toBeNull()
      })

      fireEvent.click(container.querySelector('[data-expand-btn="2/a"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(screen.getByText('Complete unabridged synthetic agent answer for turn two.')).toBeInTheDocument()
      })

      fireEvent.click(container.querySelector('[data-expand-work="fr_01/work"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(screen.getByText(AGENT_INTERPRETATION_DISCLAIMER)).toBeInTheDocument()
        expect(screen.getByText('Timeout branch left stale handle open before retry.')).toBeInTheDocument()
      })

      // Operator inline edit uses PillGroup radiogroup for importance, validates cr_ prefix inline, and sends PATCH.
      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.click(screen.getByRole('radio', { name: '4' }))
      const coresInput = screen.getByPlaceholderText('cr_1234abcd') as HTMLInputElement
      fireEvent.change(coresInput, { target: { value: 'invalid_domain' } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      expect(screen.getByRole('alert').textContent).toContain('cr_')
      expect(patchedBodies).toHaveLength(0)

      fireEvent.change(coresInput, { target: { value: 'cr_demo0001, cr_demo0002' } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() => {
        expect(patchedBodies).toHaveLength(1)
      })
      expect(patchedBodies[0]).toEqual({
        weight_override: 4,
        turns: [1, 2],
        tasks: ['tk_demo0001'],
        cores: ['cr_demo0001', 'cr_demo0002'],
      })

      // Unmarked filter lists unfragmented turns and jumps on click.
      fireEvent.click(screen.getByRole('tab', { name: /Unmarked/ }))
      fireEvent.click(screen.getByRole('button', { name: '#5' }))
      expect(jumpedTurns).toContain(5)
    } finally {
      unmount()
      client.clear()
    }
  })

  it('isolates edit form and expanded state when switching between cached chats with identical tp_01/fr_01 IDs', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const alphaLog: ChatMemoryResponse = {
      project: 'DEMO',
      agent_id: 'ag-alpha',
      coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
      topics: [{ id: 'tp_01', created_at: '2026-12-17T09:00:00', tasks: ['tk_alpha01'], cores: ['cr_alpha01'] }],
      fragments: [{
        id: 'fr_01',
        topic: 'tp_01',
        turns: [1, 2],
        importance: 3,
        importance_effective: 3,
        operator_tags: [],
        tasks: ['tk_alpha01'],
        cores: ['cr_alpha01'],
        created_at: '2026-12-17T09:05:00',
        tokens_est: 200,
        log: 'Alpha chat synthetic fragment summary.',
      }],
    }
    const betaLog: ChatMemoryResponse = {
      project: 'DEMO',
      agent_id: 'ag-beta',
      coverage: { total_turns: 10, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
      topics: [{ id: 'tp_01', created_at: '2026-12-17T10:00:00', tasks: ['tk_beta01'], cores: ['cr_beta01'] }],
      fragments: [{
        id: 'fr_01',
        topic: 'tp_01',
        turns: [7, 8],
        importance: 2,
        importance_effective: 2,
        operator_tags: [],
        tasks: ['tk_beta01'],
        cores: ['cr_beta01'],
        created_at: '2026-12-17T10:05:00',
        tokens_est: 180,
        log: 'Beta chat synthetic fragment summary.',
      }],
    }
    // Pre-cache ag-beta so switching to it does not unmount via LoadingSkeleton.
    client.setQueryData(['chat-memory', 'DEMO', 'ag-beta', 'log'], betaLog)

    const patches: Array<{ url: string; body: unknown }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        patches.push({ url, body })
        return Response.json({ ...betaLog.fragments[0], ...body })
      }
      if (url.includes('/api/chats/ag-alpha/memory')) {
        if (url.includes('expand=2%2Fa')) {
          return Response.json({
            ...alphaLog,
            expanded: { '2/a': { addr: '2/a', turn: 2, side: 'a', text: 'Alpha expanded answer text.', tokens_est: 30 } },
          })
        }
        if (url.includes('depth=highlights')) {
          return Response.json({
            ...alphaLog,
            fragments: [{
              ...alphaLog.fragments[0],
              highlights: {
                messages: [{
                  addr: '2/a', turn: 2, side: 'a', weight: 3, full: false,
                  shown_tokens: 10, total_tokens: 30, quotes: ['Alpha highlight quote.'],
                }],
                work: null,
              },
            }],
          })
        }
        return Response.json(alphaLog)
      }
      if (url.includes('/api/chats/ag-beta/memory')) {
        return Response.json(betaLog)
      }
      return Response.json({})
    }))

    const { container, rerender, unmount } = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPanel agentId="ag-alpha" project="DEMO" onJumpToTurn={() => {}} />
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        expect(screen.getByText('Alpha chat synthetic fragment summary.')).toBeInTheDocument()
      })
      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      await waitFor(() => {
        expect(screen.getByText('Alpha highlight quote.')).toBeInTheDocument()
      })
      fireEvent.click(container.querySelector('[data-expand-btn="2/a"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(screen.getByText('Alpha expanded answer text.')).toBeInTheDocument()
      })
      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      const turnsInput = screen.getByPlaceholderText('38-40, 42') as HTMLInputElement
      fireEvent.change(turnsInput, { target: { value: '1-4' } })

      // Switch to already-cached ag-beta (same tp_01 / fr_01 IDs).
      rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPanel agentId="ag-beta" project="DEMO" onJumpToTurn={() => {}} />
        </QueryClientProvider>,
      )

      await waitFor(() => {
        expect(screen.getByText('Beta chat synthetic fragment summary.')).toBeInTheDocument()
      })
      expect(container.querySelector('[data-edit-fragment="fr_01"]')).toBeNull()
      expect(screen.queryByText('Alpha expanded answer text.')).toBeNull()
      expect(screen.queryByText('Alpha highlight quote.')).toBeNull()

      // Open edit on ag-beta and verify its own values are sent in PATCH.
      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      expect((screen.getByPlaceholderText('38-40, 42') as HTMLInputElement).value).toBe('7–8')
      expect((screen.getByPlaceholderText('tk_1234abcd') as HTMLInputElement).value).toBe('tk_beta01')
      expect((screen.getByPlaceholderText('cr_1234abcd') as HTMLInputElement).value).toBe('cr_beta01')
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() => {
        expect(patches).toHaveLength(1)
      })
      expect(patches[0]!.url).toContain('/api/chats/ag-beta/memory/fragments/fr_01')
      expect(patches[0]!.body).toEqual({
        weight_override: null,
        turns: [7, 8],
        tasks: ['tk_beta01'],
        cores: ['cr_beta01'],
      })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('refreshes loaded highlights/expanded and invalidates Task Thread queries after PATCH edits turns', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(threadKey('tk_demo0001'), { task_id: 'tk_demo0001', entries: [] })
    client.setQueryData(threadKey('tk_demo0002'), { task_id: 'tk_demo0002', entries: [] })

    let patched = false
    let resolveLateExpand: ((res: Response) => void) | null = null
    const makeLog = (): ChatMemoryResponse => ({
      project: 'DEMO',
      agent_id: 'ag-demo01',
      coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
      topics: [{ id: 'tp_01', created_at: '2026-12-17T09:00:00', tasks: ['tk_demo0001'], cores: ['cr_demo0001'] }],
      fragments: [{
        id: 'fr_01',
        topic: 'tp_01',
        turns: patched ? [1, 2, 3] : [1, 2],
        importance: 3,
        importance_effective: 3,
        operator_tags: [],
        tasks: patched ? ['tk_demo0001', 'tk_demo0002'] : ['tk_demo0001'],
        cores: ['cr_demo0001'],
        created_at: '2026-12-17T09:05:00',
        tokens_est: patched ? 340 : 220,
        log: 'Fragment summary for turns refresh test.',
      }],
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        patched = true
        return Response.json(makeLog().fragments[0])
      }
      if (url.includes('expand=fr_01')) {
        return new Promise<Response>((resolve) => {
          resolveLateExpand = resolve
        })
      }
      if (url.includes('expand=2%2Fa')) {
        return Response.json({
          ...makeLog(),
          expanded: { '2/a': { addr: '2/a', turn: 2, side: 'a', text: 'Old expanded text before PATCH.', tokens_est: 25 } },
        })
      }
      if (url.includes('depth=highlights')) {
        return Response.json({
          ...makeLog(),
          fragments: [{
            ...makeLog().fragments[0],
            highlights: {
              messages: patched
                ? [{
                    addr: '3/u', turn: 3, side: 'u', weight: 4, full: true,
                    shown_tokens: 12, total_tokens: 12,
                    quotes: ['Fresh turn-3 highlight after PATCH.'],
                    full_text: 'Fresh turn-3 highlight after PATCH.',
                  }]
                : [{
                    addr: '2/a', turn: 2, side: 'a', weight: 3, full: false,
                    shown_tokens: 10, total_tokens: 25,
                    quotes: ['Initial turn-2 highlight before PATCH.'],
                  }],
              work: null,
            },
          }],
        })
      }
      return Response.json(makeLog())
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPanel agentId="ag-demo01" project="DEMO" onJumpToTurn={() => {}} />
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        expect(screen.getByText('Fragment summary for turns refresh test.')).toBeInTheDocument()
      })
      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      await waitFor(() => {
        expect(screen.getByText('Initial turn-2 highlight before PATCH.')).toBeInTheDocument()
      })
      fireEvent.click(container.querySelector('[data-expand-btn="2/a"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(screen.getByText('Old expanded text before PATCH.')).toBeInTheDocument()
      })
      // Start an in-flight expand before PATCH that resolves late (ignoring AbortSignal).
      fireEvent.click(container.querySelector('[data-expand-fragment="fr_01"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(resolveLateExpand).not.toBeNull()
      })

      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.change(screen.getByPlaceholderText('38-40, 42'), { target: { value: '1-3' } })
      fireEvent.change(screen.getByPlaceholderText('tk_1234abcd'), { target: { value: 'tk_demo0001, tk_demo0002' } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))

      resolveLateExpand!(Response.json({
        ...makeLog(),
        expanded: { '1/u': { addr: '1/u', turn: 1, side: 'u', text: 'Late pre-PATCH expand text.', tokens_est: 20 } },
      }))

      await waitFor(() => {
        expect(screen.getByText('Fresh turn-3 highlight after PATCH.')).toBeInTheDocument()
      })
      expect(screen.queryByText('Old expanded text before PATCH.')).toBeNull()
      expect(screen.queryByText('Late pre-PATCH expand text.')).toBeNull()
      expect(client.getQueryState(threadKey('tk_demo0001'))?.isInvalidated).toBe(true)
      expect(client.getQueryState(threadKey('tk_demo0002'))?.isInvalidated).toBe(true)
    } finally {
      unmount()
      client.clear()
    }
  })
})

describe('ChatFragmentEntry inside Task Thread', () => {
  function Harness({ entry }: { entry: ChatFragmentEntryView }) {
    const deskState = useDeskState()
    const desk: Desk = {
      ...deskState,
      view: 'my',
      detailed: false,
      openTask: () => {},
      openNote: () => {},
      ticked: new Set(),
      toggleTick: () => {},
      canTick: () => false,
    }
    return (
      <DeskProvider value={desk}>
        <ol>
          <ChatFragmentEntry taskId="tk_demo0001" project="DEMO" entry={entry} comments={[]} />
        </ol>
      </DeskProvider>
    )
  }

  it('renders chat_fragment inline with jump link, cores, and separated work expand', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const entry: ChatFragmentEntryView = {
      entry_id: 'cf_ag-demo01_fr_01',
      kind: 'chat_fragment',
      created_at: '2026-12-17T10:15:00',
      agent_id: 'ag-demo01',
      session_id: 'ses_demo01',
      fragment_id: 'fr_01',
      topic_id: 'tp_01',
      turns: [12, 13],
      importance: 4,
      importance_effective: 4,
      operator_tags: ['vision'],
      cores: ['cr_demo0001'],
      tokens_est: 320,
      log: 'Evaluated synthetic retry boundaries and documented findings.',
      highlights: {
        messages: [{
          addr: '12/u',
          turn: 12,
          side: 'u',
          weight: 4,
          full: true,
          shown_tokens: 18,
          total_tokens: 18,
          quotes: ['Retry only timeouts, show test failures immediately.'],
          full_text: 'Retry only timeouts, show test failures immediately.',
        }],
        work: {
          addr: 'fr_01/work',
          desc: 'Retry classification points in synthetic verifier.',
          files: ['scripts/demo_verify.py'],
          tokens_est: 140,
        },
      },
    }

    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/api/chats/ag-demo01/memory') && url.includes('expand=fr_01%2Fwork')) {
        return Response.json({
          project: 'DEMO',
          agent_id: 'ag-demo01',
          coverage: { total_turns: 14, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
          topics: [],
          fragments: [],
          expanded: {
            'fr_01/work': {
              addr: 'fr_01/work',
              disclaimer: AGENT_INTERPRETATION_DISCLAIMER,
              desc: 'Retry classification points in synthetic verifier.',
              where: ['scripts/demo_verify.py — classify_exit()'],
              findings: ['Exit 124 maps to slot timeout; exit 1 maps to assertion failure.'],
              tokens_est: 140,
            },
          },
        })
      }
      return Response.json({})
    }))

    const { container, rerender, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Harness entry={entry} />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      expect(screen.getByText('Evaluated synthetic retry boundaries and documented findings.')).toBeInTheDocument()
      expect(screen.getByText('cr_demo0001')).toBeInTheDocument()
      const link = container.querySelector('[data-fragment-chat-link="fr_01"]') as HTMLAnchorElement
      expect(link.getAttribute('href')).toBe('/chats#project=DEMO&agent=ag-demo01&sel=ses_demo01&turn=12')

      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      fireEvent.click(container.querySelector('[data-expand-work="fr_01/work"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(screen.getByText(AGENT_INTERPRETATION_DISCLAIMER)).toBeInTheDocument()
        expect(screen.getByText('Exit 124 maps to slot timeout; exit 1 maps to assertion failure.')).toBeInTheDocument()
      })

      // Simulating Task Thread refetch after PATCH updates turns: stale expanded findings clear cleanly.
      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <Harness entry={{ ...entry, turns: [12, 13, 14], log: 'Updated synthetic retry boundaries after PATCH.' }} />
          </MemoryRouter>
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(screen.getByText('Updated synthetic retry boundaries after PATCH.')).toBeInTheDocument()
      })
      expect(screen.queryByText('Exit 124 maps to slot timeout; exit 1 maps to assertion failure.')).toBeNull()
    } finally {
      unmount()
      client.clear()
    }
  })

  it('renders both < and > paired_contexts on a single message and ignores >9-digit markup tokens', async () => {
    expect(isMarkupLine(`#a(3; ${'9'.repeat(4400)})`)).toBe(false)

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const pairBoth = [
      {
        direction: '<' as const,
        addr: '3/a',
        quotes: ['Should paired links remain strictly 1-hop?'],
      },
      {
        direction: '>' as const,
        addr: '4/a',
        quotes: ['Explicit empty arrays detach inherited topic links.'],
      },
    ]
    const entry: ChatFragmentEntryView = {
      entry_id: 'cf_ag-demo02_fr_01',
      kind: 'chat_fragment',
      created_at: '2026-12-17T15:00:00',
      agent_id: 'ag-demo02',
      session_id: 'ses_demo02',
      fragment_id: 'fr_01',
      topic_id: 'tp_01',
      turns: [4, 5],
      importance: 4,
      importance_effective: 4,
      operator_tags: [],
      cores: [],
      tokens_est: 210,
      log: 'Confirmed bidirectional paired contexts on one turn.',
      quotes: [{
        addr: '4/u',
        turn: 4,
        side: 'u',
        weight: 4,
        quotes: ['Yes, keep single-hop safeguards; now how should empty detach behave?'],
        paired_context: pairBoth[0],
        paired_contexts: pairBoth,
      }],
      highlights: {
        messages: [{
          addr: '4/u',
          turn: 4,
          side: 'u',
          weight: 4,
          full: false,
          shown_tokens: 16,
          total_tokens: 40,
          quotes: ['Yes, keep single-hop safeguards; now how should empty detach behave?'],
          paired_context: pairBoth[0],
          paired_contexts: pairBoth,
        }],
        work: null,
      },
    }

    const { unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Harness entry={entry} />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      fireEvent.click(screen.getByRole('tab', { name: 'Key quotes' }))
      await waitFor(() => {
        expect(screen.getByText('Should paired links remain strictly 1-hop?')).toBeInTheDocument()
        expect(screen.getByText('Explicit empty arrays detach inherited topic links.')).toBeInTheDocument()
      })
      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      await waitFor(() => {
        expect(screen.getByText('Should paired links remain strictly 1-hop?')).toBeInTheDocument()
        expect(screen.getByText('Explicit empty arrays detach inherited topic links.')).toBeInTheDocument()
      })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('clears in-flight Full button disabled state across A -> B -> A transitions and updates paired_contexts-only refetches', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let sawPendingFull = false
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => {
      sawPendingFull = true
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'))
        })
      })
    }))

    const stateA: ChatFragmentEntryView = {
      entry_id: 'cf_demo_fr_01',
      kind: 'chat_fragment',
      created_at: '2026-12-18T09:00:00',
      agent_id: 'demo-chat-01',
      session_id: 'ses_demo01',
      fragment_id: 'fr_01',
      topic_id: 'tp_01',
      turns: [4],
      importance: 3,
      importance_effective: 3,
      operator_tags: [],
      cores: [],
      tokens_est: 120,
      log: 'State A fragment summary.',
      quotes: [{
        addr: '4/a',
        turn: 4,
        side: 'a',
        weight: 3,
        quotes: ['Initial forward question quote.'],
      }],
      highlights: {
        messages: [{
          addr: '4/a',
          turn: 4,
          side: 'a',
          weight: 3,
          full: false,
          shown_tokens: 10,
          total_tokens: 45,
          quotes: ['Initial forward question quote.'],
        }],
        work: null,
      },
    }

    const stateB: ChatFragmentEntryView = {
      ...stateA,
      turns: [4, 5],
      tokens_est: 180,
      log: 'State B temporarily widened fragment summary.',
    }

    const { container, rerender, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Harness entry={stateA} />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      // 1) A -> B -> A while Full expand is in flight on A: returning to A must leave Full enabled (not stuck disabled).
      fireEvent.click(screen.getByRole('tab', { name: 'Highlights' }))
      const expandBtnA = await waitFor(() => {
        const btn = container.querySelector('[data-expand-btn="4/a"]') as HTMLButtonElement | null
        expect(btn).not.toBeNull()
        return btn!
      })
      fireEvent.click(expandBtnA)
      await waitFor(() => {
        expect(sawPendingFull).toBe(true)
        expect((container.querySelector('[data-expand-btn="4/a"]') as HTMLButtonElement).disabled).toBe(true)
      })

      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <Harness entry={stateB} />
          </MemoryRouter>
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect((container.querySelector('[data-expand-btn="4/a"]') as HTMLButtonElement).disabled).toBe(false)
      })

      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <Harness entry={stateA} />
          </MemoryRouter>
        </QueryClientProvider>,
      )
      expect((container.querySelector('[data-expand-btn="4/a"]') as HTMLButtonElement).disabled).toBe(false)
      expect(container.querySelectorAll('[data-paired-context]')).toHaveLength(0)

      // 2) External turn 5/u arrives outside fragment turns [4]: refetch adds only paired_contexts.
      const pairFollowUp = [{
        direction: '>' as const,
        addr: '5/u',
        quotes: ['Follow-up answer arriving outside fragment turns.'],
      }]
      const stateAWithPair: ChatFragmentEntryView = {
        ...stateA,
        quotes: [{
          ...stateA.quotes![0]!,
          paired_context: pairFollowUp[0],
          paired_contexts: pairFollowUp,
        }],
        highlights: {
          messages: [{
            ...stateA.highlights!.messages[0]!,
            paired_context: pairFollowUp[0],
            paired_contexts: pairFollowUp,
          }],
          work: null,
        },
      }

      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <Harness entry={stateAWithPair} />
          </MemoryRouter>
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(container.querySelectorAll('[data-paired-context]')).toHaveLength(1)
        expect(screen.getByText('Follow-up answer arriving outside fragment turns.')).toBeInTheDocument()
      })

      fireEvent.click(screen.getByRole('tab', { name: 'Key quotes' }))
      await waitFor(() => {
        expect(container.querySelectorAll('[data-paired-context]')).toHaveLength(1)
        expect(screen.getByText('Follow-up answer arriving outside fragment turns.')).toBeInTheDocument()
      })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('toggles chat memory pill (Memory: on/off with tooltip source) and project memory PillGroup (As for all / On / Off)', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let curChatState: ChatMemoryStateView = {
      enabled: false,
      source: 'global',
      chat_mode: 'inherit',
      project_mode: 'inherit',
      global_enabled: false,
      project: 'DEMO',
    }
    let curProjOwn: boolean | null = null
    const chatPosts: Array<{ enabled: boolean | null; project?: string }> = []
    const projPosts: Array<{ enabled: boolean | null }> = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/api/chats/demo-chat-01/memory/mode') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean | null; project?: string }
        chatPosts.push(body)
        if (body.enabled === true) {
          curChatState = { ...curChatState, enabled: true, source: 'chat', chat_mode: 'on' }
        } else if (body.enabled === false) {
          curChatState = { ...curChatState, enabled: false, source: 'chat', chat_mode: 'off' }
        } else {
          const eff = curProjOwn ?? false
          curChatState = {
            ...curChatState,
            enabled: eff,
            source: curProjOwn == null ? 'global' : 'project',
            chat_mode: 'inherit',
          }
        }
        return Response.json({ project: 'DEMO', agent_id: 'demo-chat-01', state: curChatState })
      }
      if (url.includes('/api/projects/DEMO/memory')) {
        if (init?.method === 'POST') {
          const body = JSON.parse(String(init.body)) as { enabled: boolean | null }
          projPosts.push(body)
          curProjOwn = body.enabled
        }
        return Response.json({
          project: 'DEMO',
          own: curProjOwn,
          mode: curProjOwn == null ? 'inherit' : (curProjOwn ? 'on' : 'off'),
          enabled: curProjOwn ?? false,
          source: curProjOwn == null ? 'global' : 'project',
          global_enabled: false,
        })
      }
      return Response.json({
        project: 'DEMO',
        agent_id: 'demo-chat-01',
        state: curChatState,
        coverage: { total_turns: 0, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
        topics: [],
        fragments: [],
      })
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <div className="flex items-center gap-8">
          <ChatMemoryPill agentId="demo-chat-01" project="DEMO" />
          <ProjectMemorySwitch project="DEMO" />
        </div>
      </QueryClientProvider>,
    )

    try {
      const pill = await waitFor(() => {
        const el = container.querySelector('[data-chat-memory-pill="demo-chat-01"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: off')
        expect(el?.title).toBe('as in all projects')
        return el!
      })

      // Click pill -> menu opens -> pick On -> pill turns to "Memory: on" with tooltip "enabled in this chat".
      fireEvent.click(pill)
      fireEvent.click(container.querySelector('[data-memory-choice="on"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(chatPosts).toEqual([{ enabled: true, project: 'DEMO' }])
        expect(pill.textContent).toContain('Memory: on')
        expect(pill.title).toBe('enabled in this chat')
      })

      // Project PillGroup: pick On -> sends POST /api/projects/DEMO/memory {enabled: true}.
      fireEvent.click(screen.getByRole('radio', { name: 'On' }))
      await waitFor(() => {
        expect(projPosts).toEqual([{ enabled: true }])
      })

      // Reset chat pill back to "As in project" -> inherits project On with tooltip "as in project".
      fireEvent.click(pill)
      fireEvent.click(container.querySelector('[data-memory-choice="inherit"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(chatPosts).toHaveLength(2)
        expect(chatPosts[1]).toEqual({ enabled: null, project: 'DEMO' })
        expect(pill.textContent).toContain('Memory: on')
        expect(pill.title).toBe('as in project')
      })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('shows unavailable state instead of false Memory: off on 503 and syncs ChatMemoryModeControl across separate caches via BroadcastChannel', async () => {
    let failGet = true
    let serverChatEnabled = true

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      const parsed = new URL(url, 'http://127.0.0.1:8123')
      if (parsed.pathname === '/api/chats/demo-chat-err/memory') {
        if (failGet) {
          return new Response(JSON.stringify({ detail: 'chat memory state is busy' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          })
        }
      }
      if (parsed.pathname === '/api/chats/demo-chat-sync/memory') {
        return new Response(
          JSON.stringify({
            project: 'DEMO',
            agent_id: 'demo-chat-sync',
            state: {
              enabled: serverChatEnabled,
              source: 'chat',
              chat_mode: serverChatEnabled ? 'on' : 'off',
              project_mode: 'inherit',
              global_enabled: false,
              project: 'DEMO',
            },
            coverage: {
              total_turns: 0,
              unmarked_turns: [],
              unfragmented_turns: [],
              skipped_turns: [],
            },
            topics: [],
            fragments: [],
            expanded: {},
          } satisfies ChatMemoryResponse),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      throw new Error(`Unexpected fetch: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    // 1) 503 without cached state -> pill shows "Memory: unavailable", never "Memory: off" or "as in all projects".
    const errClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const errView = render(
      <QueryClientProvider client={errClient}>
        <ChatMemoryPill agentId="demo-chat-err" project="DEMO" />
      </QueryClientProvider>,
    )
    try {
      const pill = await waitFor(() => {
        const el = errView.container.querySelector('[data-chat-memory-pill="demo-chat-err"]') as HTMLButtonElement | null
        expect(el?.getAttribute('data-memory-enabled')).toBe('error')
        return el!
      })
      expect(pill.textContent).toContain('Memory: unavailable')
      expect(pill.textContent).not.toContain('Memory: off')
      expect(pill.title).not.toBe('as in all projects')
      expect(pill.title).toContain('chat memory state is busy')

      fireEvent.click(pill)
      const choices = Array.from(errView.container.querySelectorAll('[role="menuitemradio"]'))
      expect(choices.every((el) => el.getAttribute('aria-checked') === 'false')).toBe(true)
    } finally {
      failGet = false
      errView.unmount()
      errClient.clear()
    }

    // 2) Two separate QueryClients (pill in cache A, dialog ChatMemoryModeControl in cache B) both update on BroadcastChannel(SETTINGS_CHANNEL).
    const pillClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const dialogClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const dualView = render(
      <div>
        <QueryClientProvider client={pillClient}>
          <ChatMemoryPill agentId="demo-chat-sync" project="DEMO" />
        </QueryClientProvider>
        <QueryClientProvider client={dialogClient}>
          <div data-dialog-control>
            <ChatMemoryModeControl agentId="demo-chat-sync" project="DEMO" />
          </div>
        </QueryClientProvider>
      </div>,
    )
    try {
      const syncPill = await waitFor(() => {
        const el = dualView.container.querySelector('[data-chat-memory-pill="demo-chat-sync"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      const dialogWrap = dualView.container.querySelector('[data-dialog-control]') as HTMLElement
      await waitFor(() => {
        const onRadio = Array.from(dialogWrap.querySelectorAll('[role="radio"]')).find((r) => r.textContent === 'On')
        expect(onRadio?.getAttribute('aria-checked')).toBe('true')
      })

      // External window flips chat memory On -> Off and posts BroadcastChannel(SETTINGS_CHANNEL).
      serverChatEnabled = false
      const sender = new BroadcastChannel(SETTINGS_CHANNEL)
      sender.postMessage(null)
      sender.close()

      await waitFor(() => {
        expect(syncPill.textContent).toContain('Memory: off')
        const offRadio = Array.from(dialogWrap.querySelectorAll('[role="radio"]')).find((r) => r.textContent === 'Off')
        expect(offRadio?.getAttribute('aria-checked')).toBe('true')
      })
    } finally {
      dualView.unmount()
      pillClient.clear()
      dialogClient.clear()
    }
  })

  it('keeps ChatMemoryPill disabled per chat while overlapping writes for chats A and B are in flight', async () => {
    const serverEnabled: Record<string, boolean> = {
      'demo-chat-a': true,
      'demo-chat-b': false,
    }
    const pendingPosts: Record<string, Array<() => void>> = {
      'demo-chat-a': [],
      'demo-chat-b': [],
    }

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const method = init?.method ?? 'GET'
      const match = url.match(/\/api\/chats\/([^/]+)\/memory/)
      const agent = match ? decodeURIComponent(match[1]) : 'demo-chat-a'
      const enabled = serverEnabled[agent] ?? false
      const makeState = (on: boolean): ChatMemoryStateView => ({
        enabled: on,
        source: 'chat',
        global_enabled: false,
        chat_mode: on ? 'on' : 'off',
        project_mode: 'inherit',
        project: 'DEMO',
      })
      if (method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
        const nextOn = Boolean(body.enabled)
        return new Promise<Response>((resolve) => {
          pendingPosts[agent] = pendingPosts[agent] ?? []
          pendingPosts[agent].push(() => {
            serverEnabled[agent] = nextOn
            resolve(Response.json({ state: makeState(nextOn) }))
          })
        })
      }
      return Promise.resolve(Response.json({
        state: makeState(enabled),
        topics: [],
        fragments: [],
        depth: 'log',
      }))
    }))

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPill agentId="demo-chat-a" project="DEMO" />
      </QueryClientProvider>,
    )
    try {
      // Wait for Chat A to load as Memory: on, then start writing Off (kept in flight).
      const pillA = await waitFor(() => {
        const el = view.container.querySelector('[data-chat-memory-pill="demo-chat-a"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      fireEvent.click(pillA)
      const offChoiceA = view.container.querySelector('[data-chat-memory-menu="demo-chat-a"] [data-memory-choice="off"]') as HTMLButtonElement
      fireEvent.click(offChoiceA)

      await waitFor(() => {
        expect(pendingPosts['demo-chat-a'].length).toBe(1)
        expect(pillA.disabled).toBe(true)
      })

      // Switch the same pill instance to Chat B: B is NOT pending yet, then start writing On on B.
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="demo-chat-b" project="DEMO" />
        </QueryClientProvider>,
      )
      const pillB = await waitFor(() => {
        const el = view.container.querySelector('[data-chat-memory-pill="demo-chat-b"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: off')
        return el!
      })
      expect(pillB.disabled).toBe(false)

      fireEvent.click(pillB)
      const onChoiceB = view.container.querySelector('[data-chat-memory-menu="demo-chat-b"] [data-memory-choice="on"]') as HTMLButtonElement
      fireEvent.click(onChoiceB)

      await waitFor(() => {
        expect(pendingPosts['demo-chat-b'].length).toBe(1)
        expect(pillB.disabled).toBe(true)
      })

      // Switch back to Chat A before either write finishes: A MUST still be disabled!
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="demo-chat-a" project="DEMO" />
        </QueryClientProvider>,
      )
      const pillAReturn = view.container.querySelector('[data-chat-memory-pill="demo-chat-a"]') as HTMLButtonElement
      expect(pillAReturn.disabled).toBe(true)

      // Finishing Chat B's write must NOT unlock Chat A while A's write is still in flight.
      pendingPosts['demo-chat-b'].shift()!()
      await waitFor(() => {
        expect(pillAReturn.disabled).toBe(true)
      })

      // Finishing Chat A's write unlocks A and updates its status to Memory: off.
      pendingPosts['demo-chat-a'].shift()!()
      await waitFor(() => {
        expect(pillAReturn.disabled).toBe(false)
        expect(pillAReturn.textContent).toContain('Memory: off')
      })
    } finally {
      view.unmount()
      client.clear()
    }
  })

  it('disables ChatMemoryModeControl per chat while a write is in flight so a second click cannot race', async () => {
    const serverEnabled: Record<string, boolean> = {
      'demo-chat-a': true,
      'demo-chat-b': false,
    }
    const pendingPosts: Record<string, Array<() => void>> = {
      'demo-chat-a': [],
      'demo-chat-b': [],
    }

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const method = init?.method ?? 'GET'
      const match = url.match(/\/api\/chats\/([^/]+)\/memory/)
      const agent = match ? decodeURIComponent(match[1]) : 'demo-chat-a'
      const makeState = (on: boolean): ChatMemoryStateView => ({
        enabled: on,
        source: 'chat',
        global_enabled: false,
        chat_mode: on ? 'on' : 'off',
        project_mode: 'inherit',
        project: 'DEMO',
      })
      if (method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
        const nextOn = Boolean(body.enabled)
        return new Promise<Response>((resolve) => {
          pendingPosts[agent].push(() => {
            serverEnabled[agent] = nextOn
            resolve(Response.json({ state: makeState(nextOn) }))
          })
        })
      }
      return Promise.resolve(Response.json({
        state: makeState(serverEnabled[agent] ?? false),
        topics: [],
        fragments: [],
        depth: 'log',
      }))
    }))

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = render(
      <QueryClientProvider client={client}>
        <ChatMemoryModeControl agentId="demo-chat-a" project="DEMO" />
      </QueryClientProvider>,
    )
    try {
      const getRadio = (label: string) =>
        Array.from(view.container.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
          .find((el) => el.textContent === label)!

      await waitFor(() => {
        expect(getRadio('On').getAttribute('aria-checked')).toBe('true')
      })

      fireEvent.click(getRadio('Off'))
      await waitFor(() => {
        expect(pendingPosts['demo-chat-a'].length).toBe(1)
        expect(getRadio('On').disabled).toBe(true)
        expect(getRadio('Off').disabled).toBe(true)
      })
      // Clicking On while Off is in flight must not start a parallel POST.
      fireEvent.click(getRadio('On'))
      expect(pendingPosts['demo-chat-a'].length).toBe(1)

      // Switching to chat B keeps B interactive, and returning to A keeps A disabled.
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryModeControl agentId="demo-chat-b" project="DEMO" />
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(getRadio('Off').getAttribute('aria-checked')).toBe('true')
        expect(getRadio('On').disabled).toBe(false)
      })
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryModeControl agentId="demo-chat-a" project="DEMO" />
        </QueryClientProvider>,
      )
      expect(getRadio('On').disabled).toBe(true)

      pendingPosts['demo-chat-a'].shift()!()
      await waitFor(() => {
        expect(getRadio('Off').getAttribute('aria-checked')).toBe('true')
        expect(getRadio('On').disabled).toBe(false)
      })
    } finally {
      view.unmount()
      client.clear()
    }
  })

  it('disables ProjectMemorySwitch per project while a write is in flight so a second click cannot race', async () => {
    const serverMode: Record<string, { mode: 'on' | 'off' | 'inherit'; enabled: boolean }> = {
      ALPHA: { mode: 'on', enabled: true },
      BETA: { mode: 'off', enabled: false },
    }
    const pendingPosts: Record<string, Array<() => void>> = { ALPHA: [], BETA: [] }

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const method = init?.method ?? 'GET'
      const match = url.match(/\/api\/projects\/([^/]+)\/memory/)
      const project = match ? decodeURIComponent(match[1]) : 'ALPHA'
      const makeRow = (mode: 'on' | 'off' | 'inherit', enabled: boolean) => ({
        project,
        own: mode === 'inherit' ? null : enabled,
        mode,
        enabled,
        source: mode === 'inherit' ? 'global' : 'project',
        global_enabled: false,
      })
      if (method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
        const nextMode = body.enabled === null ? 'inherit' : (body.enabled ? 'on' : 'off')
        const nextEnabled = Boolean(body.enabled)
        return new Promise<Response>((resolve) => {
          pendingPosts[project].push(() => {
            serverMode[project] = { mode: nextMode, enabled: nextEnabled }
            resolve(Response.json(makeRow(nextMode, nextEnabled)))
          })
        })
      }
      const cur = serverMode[project]
      return Promise.resolve(Response.json(makeRow(cur.mode, cur.enabled)))
    }))

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = render(
      <QueryClientProvider client={client}>
        <ProjectMemorySwitch project="ALPHA" />
      </QueryClientProvider>,
    )
    try {
      const getRadio = (label: string) =>
        Array.from(view.container.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
          .find((el) => el.textContent === label)!

      await waitFor(() => {
        expect(getRadio('On').getAttribute('aria-checked')).toBe('true')
      })

      fireEvent.click(getRadio('Off'))
      await waitFor(() => {
        expect(pendingPosts.ALPHA.length).toBe(1)
        expect(getRadio('On').disabled).toBe(true)
      })
      fireEvent.click(getRadio('On'))
      expect(pendingPosts.ALPHA.length).toBe(1)

      view.rerender(
        <QueryClientProvider client={client}>
          <ProjectMemorySwitch project="BETA" />
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(getRadio('Off').getAttribute('aria-checked')).toBe('true')
        expect(getRadio('On').disabled).toBe(false)
      })

      view.rerender(
        <QueryClientProvider client={client}>
          <ProjectMemorySwitch project="ALPHA" />
        </QueryClientProvider>,
      )
      expect(getRadio('On').disabled).toBe(true)

      pendingPosts.ALPHA.shift()!()
      await waitFor(() => {
        expect(getRadio('Off').getAttribute('aria-checked')).toBe('true')
        expect(getRadio('On').disabled).toBe(false)
      })
    } finally {
      view.unmount()
      client.clear()
    }
  })

  it('shares in-flight lock between ChatMemoryModeControl and ChatMemoryPill for the same chat', async () => {
    let serverOn = true
    const pendingPosts: Array<() => void> = []

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const makeState = (on: boolean): ChatMemoryStateView => ({
        enabled: on,
        source: 'chat',
        global_enabled: false,
        chat_mode: on ? 'on' : 'off',
        project_mode: 'inherit',
        project: 'DEMO',
      })
      if (method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
        const nextOn = Boolean(body.enabled)
        return new Promise<Response>((resolve) => {
          pendingPosts.push(() => {
            serverOn = nextOn
            resolve(Response.json({ state: makeState(nextOn) }))
          })
        })
      }
      return Promise.resolve(Response.json({
        state: makeState(serverOn),
        topics: [],
        fragments: [],
        depth: 'log',
      }))
    }))

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = render(
      <QueryClientProvider client={client}>
        <div data-dialog-wrap>
          <ChatMemoryModeControl agentId="demo-chat-shared" project="DEMO" />
        </div>
        <div data-pill-wrap>
          <ChatMemoryPill agentId="demo-chat-shared" project="DEMO" />
        </div>
      </QueryClientProvider>,
    )
    try {
      const dialogWrap = view.container.querySelector('[data-dialog-wrap]') as HTMLElement
      const pill = await waitFor(() => {
        const el = view.container.querySelector('[data-chat-memory-pill="demo-chat-shared"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      const dialogOff = Array.from(dialogWrap.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
        .find((el) => el.textContent === 'Off')!

      // Open the pill menu before clicking Off in the dialog so we test both the trigger and menu items.
      fireEvent.click(pill)
      const pillOnItem = view.container.querySelector('[data-chat-memory-menu="demo-chat-shared"] [data-memory-choice="on"]') as HTMLButtonElement
      expect(pillOnItem.disabled).toBe(false)

      fireEvent.click(dialogOff)
      await waitFor(() => {
        expect(pendingPosts.length).toBe(1)
        expect(pill.disabled).toBe(true)
        expect(pillOnItem.disabled).toBe(true)
      })
      // Clicking On from the pill while the dialog's Off POST is in flight must not send a second POST.
      fireEvent.click(pillOnItem)
      expect(pendingPosts.length).toBe(1)

      pendingPosts.shift()!()
      await waitFor(() => {
        expect(pill.disabled).toBe(false)
        expect(pill.textContent).toContain('Memory: off')
        expect(dialogOff.getAttribute('aria-checked')).toBe('true')
      })
    } finally {
      view.unmount()
      client.clear()
    }
  })

  it('displays and edits fragment weight_override (0..6 and Auto/null reset) without mutating raw importance', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let currentWeightOverride: number | null = null
    const patchBodies: Array<Record<string, unknown>> = []

    const makeResponse = (): ChatMemoryResponse => ({
      project: 'DEMO',
      agent_id: 'synth-weight-chat',
      coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
      topics: [{ id: 'tp_01', created_at: '2026-12-19T10:00:00', tasks: ['tk_demo0001'], cores: [] }],
      fragments: [{
        id: 'fr_01',
        topic: 'tp_01',
        turns: [1, 2],
        importance: 2,
        importance_effective: 2,
        memory_weight: 2,
        weight_override: currentWeightOverride,
        operator_tags: [],
        tasks: ['tk_demo0001'],
        cores: [],
        created_at: '2026-12-19T10:05:00',
        tokens_est: 180,
        log: 'Synthetic fragment for weight_override UI test.',
      }],
    })

    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        patchBodies.push(body)
        currentWeightOverride = (body.weight_override as number | null) ?? null
        return Response.json({
          project: 'DEMO',
          agent_id: 'synth-weight-chat',
          fragment: makeResponse().fragments[0],
        })
      }
      return Response.json(makeResponse())
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatMemoryPanel agentId="synth-weight-chat" project="DEMO" onJumpToTurn={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        const badge = container.querySelector('[data-fragment-weight="fr_01"]')
        expect(badge?.textContent).toBe('★2')
        expect(badge?.getAttribute('data-weight-override')).toBe('auto')
      })

      // Set manual weight_override = 6.
      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.click(screen.getByRole('radio', { name: '6' }))
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))

      await waitFor(() => {
        expect(patchBodies).toHaveLength(1)
        const badge = container.querySelector('[data-fragment-weight="fr_01"]')
        expect(badge?.textContent).toContain('★6')
        expect(badge?.textContent).toContain('manual')
        expect(badge?.getAttribute('data-weight-override')).toBe('6')
      })
      expect(patchBodies[0]).toEqual({
        weight_override: 6,
        turns: [1, 2],
        tasks: ['tk_demo0001'],
        cores: [],
      })

      // Reset weight_override back to Auto (null).
      fireEvent.click(container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.click(screen.getByRole('radio', { name: 'Auto' }))
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))

      await waitFor(() => {
        expect(patchBodies).toHaveLength(2)
        const badge = container.querySelector('[data-fragment-weight="fr_01"]')
        expect(badge?.textContent).toBe('★2')
        expect(badge?.getAttribute('data-weight-override')).toBe('auto')
      })
      expect(patchBodies[1]).toEqual({
        weight_override: null,
        turns: [1, 2],
        tasks: ['tk_demo0001'],
        cores: [],
      })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('views, adds, removes, clears inherited_from parents in ChatMemoryPill and displays server 422 errors', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let parents: Array<{ chat: string; up_to_turn: number; added_at: string; source: string }> = [
      { chat: 'synth-parent-01', up_to_turn: 8, added_at: '2026-12-19T09:00:00', source: 'ui' },
    ]
    const patchPayloads: unknown[] = []

    const makeLineage = (): ChatLineageResponse => ({
      project: 'DEMO',
      agent_id: 'synth-lineage-chat',
      lineage: {
        snapshot_id: 2,
        inherited_from: parents,
        suppressed_auto_forks: [],
      },
      effective_cutoffs: Object.fromEntries(parents.map((p) => [p.chat, p.up_to_turn])),
      ancestor_order: parents.map((p) => p.chat),
    })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/memory/lineage')) {
        if (init?.method === 'PATCH') {
          const body = JSON.parse(String(init.body)) as { inherited_from: Array<{ chat: string; up_to_turn?: number }> }
          patchPayloads.push(body)
          if (body.inherited_from.some((p) => p.chat === 'synth-cycle-chat')) {
            return new Response(
              JSON.stringify({ detail: 'inheritance cycle detected: synth-cycle-chat -> synth-lineage-chat' }),
              { status: 422, headers: { 'Content-Type': 'application/json' } },
            )
          }
          parents = body.inherited_from.map((p) => ({
            chat: p.chat,
            up_to_turn: p.up_to_turn ?? 15,
            added_at: '2026-12-19T09:10:00',
            source: 'ui',
          }))
          return Response.json(makeLineage())
        }
        return Response.json(makeLineage())
      }
      return Response.json({
        project: 'DEMO',
        agent_id: 'synth-lineage-chat',
        state: {
          enabled: true,
          source: 'chat',
          chat_mode: 'on',
          project_mode: 'inherit',
          global_enabled: false,
          project: 'DEMO',
        },
        coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
        topics: [],
        fragments: [],
      })
    }))

    const { container, unmount } = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPill agentId="synth-lineage-chat" project="DEMO" />
      </QueryClientProvider>,
    )

    try {
      const pill = await waitFor(() => {
        const el = container.querySelector('[data-chat-memory-pill="synth-lineage-chat"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      fireEvent.click(pill)

      await waitFor(() => {
        expect(container.querySelector('[data-lineage-parent="synth-parent-01"]')?.textContent).toContain('synth-parent-01:8')
      })

      // Add a parent with explicit :turn; existing parent extra fields (added_at/source) must be stripped.
      const input = container.querySelector('[data-lineage-input]') as HTMLInputElement
      fireEvent.change(input, { target: { value: 'synth-parent-02:12' } })
      fireEvent.click(container.querySelector('[data-lineage-add]') as HTMLButtonElement)

      await waitFor(() => {
        expect(container.querySelector('[data-lineage-parent="synth-parent-02"]')?.textContent).toContain('synth-parent-02:12')
      })
      expect(patchPayloads[0]).toEqual({
        inherited_from: [
          { chat: 'synth-parent-01', up_to_turn: 8 },
          { chat: 'synth-parent-02', up_to_turn: 12 },
        ],
      })
      expect(input.value).toBe('')

      // Server 422 (DAG cycle) shows detail inline without corrupting current parent list.
      fireEvent.change(input, { target: { value: 'synth-cycle-chat' } })
      fireEvent.click(container.querySelector('[data-lineage-add]') as HTMLButtonElement)
      await waitFor(() => {
        expect(container.querySelector('[data-lineage-error]')?.textContent).toContain('inheritance cycle detected')
      })
      expect(container.querySelector('[data-lineage-parent="synth-parent-01"]')).not.toBeNull()
      expect(container.querySelector('[data-lineage-parent="synth-parent-02"]')).not.toBeNull()

      // Remove one parent via x button.
      fireEvent.click(container.querySelector('[data-lineage-remove="synth-parent-01"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(container.querySelector('[data-lineage-parent="synth-parent-01"]')).toBeNull()
        expect(container.querySelector('[data-lineage-parent="synth-parent-02"]')).not.toBeNull()
      })

      // Clear remaining parents.
      fireEvent.click(container.querySelector('[data-lineage-clear]') as HTMLButtonElement)
      await waitFor(() => {
        expect(container.querySelector('[data-lineage-empty]')).not.toBeNull()
      })
      expect(patchPayloads[patchPayloads.length - 1]).toEqual({ inherited_from: [] })
    } finally {
      unmount()
      client.clear()
    }
  })

  it('prevents stale PATCH /memory/lineage responses from corrupting chats across A -> B -> A switches', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const serverParents: Record<string, Array<{ chat: string; up_to_turn: number }>> = {
      'synth-chat-a': [{ chat: 'synth-root-a', up_to_turn: 5 }],
      'synth-chat-b': [{ chat: 'synth-root-b', up_to_turn: 3 }],
    }
    const pendingPatches: Record<string, Array<() => void>> = {
      'synth-chat-a': [],
      'synth-chat-b': [],
    }
    let failNextAPatch = false

    const makeLineage = (agent: string): ChatLineageResponse => ({
      project: 'DEMO',
      agent_id: agent,
      lineage: {
        snapshot_id: 1,
        inherited_from: serverParents[agent] ?? [],
        suppressed_auto_forks: [],
      },
      effective_cutoffs: Object.fromEntries((serverParents[agent] ?? []).map((p) => [p.chat, p.up_to_turn])),
      ancestor_order: (serverParents[agent] ?? []).map((p) => p.chat),
    })

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const method = init?.method ?? 'GET'
      const match = url.match(/\/api\/chats\/([^/]+)\/memory/)
      const agent = match ? decodeURIComponent(match[1]) : 'synth-chat-a'

      if (url.includes('/memory/lineage')) {
        if (method === 'PATCH') {
          const body = JSON.parse(String(init?.body ?? '{}')) as {
            inherited_from: Array<{ chat: string; up_to_turn?: number }>
          }
          const shouldFail = agent === 'synth-chat-a' && failNextAPatch
          return new Promise<Response>((resolve) => {
            pendingPatches[agent] = pendingPatches[agent] ?? []
            pendingPatches[agent].push(() => {
              if (shouldFail) {
                resolve(new Response(
                  JSON.stringify({ detail: 'parent chat synth-foreign is outside allowed projects' }),
                  { status: 422, headers: { 'Content-Type': 'application/json' } },
                ))
                return
              }
              serverParents[agent] = body.inherited_from.map((p) => ({
                chat: p.chat,
                up_to_turn: p.up_to_turn ?? 10,
              }))
              resolve(Response.json(makeLineage(agent)))
            })
          })
        }
        return Promise.resolve(Response.json(makeLineage(agent)))
      }

      return Promise.resolve(Response.json({
        project: 'DEMO',
        agent_id: agent,
        state: {
          enabled: true,
          source: 'chat',
          chat_mode: 'on',
          project_mode: 'inherit',
          global_enabled: false,
          project: 'DEMO',
        },
        coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
        topics: [],
        fragments: [],
      }))
    }))

    const view = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPill agentId="synth-chat-a" project="DEMO" />
      </QueryClientProvider>,
    )

    try {
      // 1) Open Chat A, start a slow PATCH adding synth-added-a:9.
      const pillA = await waitFor(() => {
        const el = view.container.querySelector('[data-chat-memory-pill="synth-chat-a"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      fireEvent.click(pillA)
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-parent="synth-root-a"]')).not.toBeNull()
      })

      fireEvent.change(view.container.querySelector('[data-lineage-input]') as HTMLInputElement, {
        target: { value: 'synth-added-a:9' },
      })
      fireEvent.click(view.container.querySelector('[data-lineage-add]') as HTMLButtonElement)
      await waitFor(() => {
        expect(pendingPatches['synth-chat-a']).toHaveLength(1)
        expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(true)
      })

      // 2) Switch A -> B while A's PATCH is in flight.
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="synth-chat-b" project="DEMO" />
        </QueryClientProvider>,
      )
      const pillB = await waitFor(() => {
        const el = view.container.querySelector('[data-chat-memory-pill="synth-chat-b"]') as HTMLButtonElement | null
        expect(el?.textContent).toContain('Memory: on')
        return el!
      })
      fireEvent.click(pillB)
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-parent="synth-root-b"]')).not.toBeNull()
      })
      expect((view.container.querySelector('[data-lineage-input]') as HTMLInputElement).value).toBe('')
      expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(false)

      // Start a PATCH on Chat B as well.
      fireEvent.change(view.container.querySelector('[data-lineage-input]') as HTMLInputElement, {
        target: { value: 'synth-added-b:6' },
      })
      fireEvent.click(view.container.querySelector('[data-lineage-add]') as HTMLButtonElement)
      await waitFor(() => {
        expect(pendingPatches['synth-chat-b']).toHaveLength(1)
        expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(true)
      })

      // 3) Switch B -> A before either PATCH finishes: A MUST still be locked!
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="synth-chat-a" project="DEMO" />
        </QueryClientProvider>,
      )
      fireEvent.click(view.container.querySelector('[data-chat-memory-pill="synth-chat-a"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-parent="synth-root-a"]')).not.toBeNull()
      })
      expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(true)

      // Finishing B's PATCH while viewing A must NOT corrupt A or unlock A.
      pendingPatches['synth-chat-b'].shift()!()
      await waitFor(() => {
        const bCache = client.getQueryData<ChatLineageResponse>(['chat-memory-lineage', 'DEMO', 'synth-chat-b'])
        expect(bCache?.lineage.inherited_from.map((p) => p.chat)).toEqual(['synth-root-b', 'synth-added-b'])
      })
      expect(view.container.querySelector('[data-lineage-parent="synth-added-b"]')).toBeNull()
      expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(true)

      // Finishing A's PATCH unlocks A and shows synth-added-a:9.
      pendingPatches['synth-chat-a'].shift()!()
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-parent="synth-added-a"]')?.textContent).toContain('synth-added-a:9')
        expect((view.container.querySelector('[data-lineage-add]') as HTMLButtonElement).disabled).toBe(false)
      })

      // 4) Start a failing 422 PATCH on A, switch A -> B, resolve A's error while on B:
      // B must NEVER show A's error; returning B -> A shows A's error cleanly.
      failNextAPatch = true
      fireEvent.change(view.container.querySelector('[data-lineage-input]') as HTMLInputElement, {
        target: { value: 'synth-foreign' },
      })
      fireEvent.click(view.container.querySelector('[data-lineage-add]') as HTMLButtonElement)
      await waitFor(() => {
        expect(pendingPatches['synth-chat-a']).toHaveLength(1)
      })

      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="synth-chat-b" project="DEMO" />
        </QueryClientProvider>,
      )
      fireEvent.click(view.container.querySelector('[data-chat-memory-pill="synth-chat-b"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-parent="synth-added-b"]')).not.toBeNull()
      })

      pendingPatches['synth-chat-a'].shift()!()
      await new Promise((r) => setTimeout(r, 20))
      expect(view.container.querySelector('[data-lineage-error]')).toBeNull()
      expect(view.container.querySelector('[data-lineage-parent="synth-root-b"]')).not.toBeNull()
      expect(view.container.querySelector('[data-lineage-parent="synth-added-b"]')).not.toBeNull()

      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPill agentId="synth-chat-a" project="DEMO" />
        </QueryClientProvider>,
      )
      fireEvent.click(view.container.querySelector('[data-chat-memory-pill="synth-chat-a"]') as HTMLButtonElement)
      await waitFor(() => {
        expect(view.container.querySelector('[data-lineage-error]')?.textContent).toContain('outside allowed projects')
      })
    } finally {
      view.unmount()
      client.clear()
    }
  })

  it.each([true, false])('refetches after stale weight_override PATCH across A -> B -> A (newer succeeds: %s)', async (success) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const makeMemory = (aid: string, wo1: number | null = null): ChatMemoryResponse => ({
      project: 'DEMO',
      agent_id: aid,
      coverage: { total_turns: 4, unmarked_turns: [], unfragmented_turns: [], skipped_turns: [] },
      topics: [{ id: 'tp_01', created_at: '2026-12-18T10:00:00', tasks: [], cores: [] }],
      fragments: [
        {
          id: 'fr_01',
          topic: 'tp_01',
          turns: [1, 2],
          importance: 3,
          importance_effective: wo1 ?? 3,
          weight_override: wo1,
          memory_weight: wo1 ?? 3,
          operator_tags: [],
          log: `First fragment of ${aid}.`,
          tasks: [],
          cores: [],
          tokens_est: 90,
          created_at: '2026-12-18T10:01:00',
        },
        {
          id: 'fr_02',
          topic: 'tp_01',
          turns: [3, 4],
          importance: 2,
          importance_effective: 2,
          weight_override: null,
          memory_weight: 2,
          operator_tags: [],
          log: `Second fragment of ${aid}.`,
          tasks: [],
          cores: [],
          tokens_est: 80,
          created_at: '2026-12-18T10:02:00',
        },
      ],
    })

    const patchResolvers: Array<(resp: Response) => void> = []
    let latestWo1: number | null = null
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const method = (init?.method ?? 'GET').toUpperCase()
      if (method === 'PATCH' && url.includes('/api/chats/synth-frag-a/memory/fragments/fr_01')) {
        return await new Promise<Response>((resolve) => {
          patchResolvers.push(resolve)
        })
      }
      if (url.includes('/api/chats/synth-frag-a/memory')) {
        return Response.json(makeMemory('synth-frag-a', latestWo1))
      }
      if (url.includes('/api/chats/synth-frag-b/memory')) {
        return Response.json(makeMemory('synth-frag-b', null))
      }
      return Response.json({})
    }))

    const view = render(
      <QueryClientProvider client={client}>
        <ChatMemoryPanel agentId="synth-frag-a" project="DEMO" onJumpToTurn={() => {}} />
      </QueryClientProvider>,
    )

    try {
      await waitFor(() => {
        expect(screen.getByText('First fragment of synth-frag-a.')).toBeInTheDocument()
      })

      // 1) Open fr_01 on A, pick weight_override = 5, submit PATCH #1 (stays in flight).
      fireEvent.click(view.container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.click(within(view.container.querySelector('[data-edit-fragment="fr_01"]') as HTMLElement).getByRole('radio', { name: '5' }))
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() => {
        expect(patchResolvers).toHaveLength(1)
      })

      // 2) Switch A -> B -> A while PATCH #1 is still in flight; editingKey resets cleanly on scope change.
      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPanel agentId="synth-frag-b" project="DEMO" onJumpToTurn={() => {}} />
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(screen.getByText('First fragment of synth-frag-b.')).toBeInTheDocument()
      })
      expect(view.container.querySelector('[data-edit-fragment]')).toBeNull()

      view.rerender(
        <QueryClientProvider client={client}>
          <ChatMemoryPanel agentId="synth-frag-a" project="DEMO" onJumpToTurn={() => {}} />
        </QueryClientProvider>,
      )
      await waitFor(() => {
        expect(screen.getByText('First fragment of synth-frag-a.')).toBeInTheDocument()
      })

      // 3) Submit newer PATCH #2 (weight_override = 1) on fr_01 AND open fr_02 editor; resolve PATCH #2 first!
      fireEvent.click(view.container.querySelector('[data-edit-btn="fr_01"]') as HTMLButtonElement)
      fireEvent.click(within(view.container.querySelector('[data-edit-fragment="fr_01"]') as HTMLElement).getByRole('radio', { name: '1' }))
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() => {
        expect(patchResolvers).toHaveLength(2)
      })

      if (!success) {
        patchResolvers[1]!(Response.json({ detail: 'invalid weight' }, { status: 422 }))
        await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled())
        latestWo1 = 5
        patchResolvers[0]!(Response.json({ fragment: makeMemory('synth-frag-a', 5).fragments[0] }))
        await waitFor(() => {
          const memory = client.getQueryData<ChatMemoryResponse>(['chat-memory', 'DEMO', 'synth-frag-a', 'log'])
          expect(memory?.fragments[0]?.weight_override).toBe(5)
        })
        expect(view.container.querySelector('[data-edit-fragment="fr_01"]')).not.toBeNull()
        return
      }

      latestWo1 = 1
      patchResolvers[1]!(Response.json({
        fragment: { ...makeMemory('synth-frag-a', 1).fragments[0] },
      }))
      await waitFor(() => {
        expect(view.container.querySelector('[data-edit-fragment="fr_01"]')).toBeNull()
      })

      // Open fr_02 editor with unsaved turns draft, then resolve stale PATCH #1 (weight_override = 5):
      // fr_02 editor MUST stay open, and fr_01 cache MUST remain weight_override = 1!
      fireEvent.click(view.container.querySelector('[data-edit-btn="fr_02"]') as HTMLButtonElement)
      expect(view.container.querySelector('[data-edit-fragment="fr_02"]')).not.toBeNull()

      patchResolvers[0]!(Response.json({
        fragment: { ...makeMemory('synth-frag-a', 5).fragments[0] },
      }))
      await new Promise((r) => setTimeout(r, 20))

      expect(view.container.querySelector('[data-edit-fragment="fr_02"]')).not.toBeNull()
      const cachedA = client.getQueryData<ChatMemoryResponse>(['chat-memory', 'DEMO', 'synth-frag-a', 'log'])
      expect(cachedA?.fragments.find((f) => f.id === 'fr_01')?.weight_override).toBe(1)
    } finally {
      view.unmount()
      client.clear()
    }
  })
})
