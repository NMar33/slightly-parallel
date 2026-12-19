import { act, cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { loadDictionaries, setLangForTests } from '../../i18n'
import { STATE_COLOR, type TermSession, type TermStall } from '../../lib/terminal'
import { Dot } from '../aqua/app/parts'
import type { AquaSession } from '../aqua/app/model'
import { TerminalButton } from './Dock'
import { StateDot } from './parts'
import { ResumeButton } from '../project/mentions'
import { OfflineBand, StallWord, showsAlertIcon, stallFor, stallLine, waitsForYou } from './stall'
import { WaitingNotice } from './waiting'

afterEach(cleanup)

const NOW = new Date('2026-12-17T12:00:00')
const stall = (code: TermStall['code'], more: Partial<TermStall> = {}): TermStall =>
  ({ code, since: '2026-12-17T10:55:00', screen: '', agent_id: 'cc-harbor01', ...more })

describe('why an agent tab stands still, on the page', () => {
  it('draws one short amber word, and none for «no network» (the band says it) or no stall', () => {
    const { rerender } = render(<StallWord s={{ stall: stall('signin') }} />)
    expect(document.querySelector('[data-stall="signin"]')).toHaveTextContent('sign-in')
    rerender(<StallWord s={{ stall: stall('offline') }} />)
    expect(document.querySelector('[data-stall]')).toBeNull()
    rerender(<StallWord s={{}} />)
    expect(document.querySelector('[data-stall]')).toBeNull()
  })

  it('says on hover what the screen shows, since when and what to do', () => {
    const line = stallLine(stall('question', { screen: 'Run the tests?' }), NOW)
    expect(line).toContain('asks a question')
    expect(line).toContain('Run the tests?')
    expect(line).toContain('1 h 5 min')
    expect(line).toContain('Answer it in its tab.')
    expect(stallLine(stall('asleep', { why: 'background_ended' }), NOW)).toContain('The background work it waited for ended.')
    expect(stallLine(stall('asleep', { why: 'message_waits' }), NOW)).toContain('A message waits for it.')
    expect(stallFor('2026-12-17T11:59:20', NOW)).toBe('40 s')
    expect(stallFor('2026-12-17T11:48:00', NOW)).toBe('12 min')
    expect(stallFor('2026-12-17T10:00:00', NOW)).toBe('2 h')
    expect(stallFor('2026-12-14T12:00:00', NOW)).toBe('3 days')
  })

  it('keeps the alert icon for sign-in and question, and uses the plain dot for other stalls', () => {
    expect(showsAlertIcon({ stall: stall('signin') })).toBe(true)
    expect(showsAlertIcon({ stall: stall('question') })).toBe(true)
    expect(showsAlertIcon({ stall: stall('not_running'), startup_question: 'login' })).toBe(false)
    expect(showsAlertIcon({ stall: stall('asleep') })).toBe(false)
    expect(showsAlertIcon({ stall: stall('offline') })).toBe(false)
    expect(showsAlertIcon({ stall: stall('draft_stuck') })).toBe(false)
    expect(showsAlertIcon({ startup_question: 'login' })).toBe(true)
    expect(showsAlertIcon({ agent_permission: { text: 'Run tests?', at: 1 } })).toBe(true)
    expect(showsAlertIcon({})).toBe(false)
  })

  it('counts ordinary waiting, sign-in and question as waiting for you — never offline, asleep or not_running', () => {
    const at = (state: TermSession['state'], code?: TermStall['code']) => ({ state, stall: code ? stall(code) : undefined })
    expect(waitsForYou(at('waiting'))).toBe(true)
    expect(waitsForYou(at('working'))).toBe(false)
    expect(waitsForYou(at('waiting', 'signin'))).toBe(true)
    expect(waitsForYou(at('working', 'signin'))).toBe(true)
    expect(waitsForYou(at('waiting', 'question'))).toBe(true)
    expect(waitsForYou(at('working', 'question'))).toBe(true)
    expect(waitsForYou(at('shell', 'not_running'))).toBe(false)
    expect(waitsForYou(at('waiting', 'not_running'))).toBe(false)
    expect(waitsForYou(at('waiting', 'asleep'))).toBe(false)
    expect(waitsForYou(at('waiting', 'draft_stuck'))).toBe(false)
    expect(waitsForYou(at('waiting', 'offline'))).toBe(false)
    expect(waitsForYou(at('working', 'offline'))).toBe(false)
  })

  it('never leaks raw question keys into the tooltip; maps each kind to its human phrase', () => {
    const cases: Array<[Partial<TermStall>, string, string[]]> = [
      [{ question: 'trust', screen: '' }, 'Waiting for a trust decision.', ['trust For', 'own. trust']],
      [{ screen: 'trust' }, 'Waiting for a trust decision.', ['trust For', 'own. trust']],
      [{ question: 'update', screen: '' }, 'Waiting for an update decision.', ['update For', 'own. update']],
      [{ question: 'survey', screen: '' }, 'agy is waiting for a survey answer.', ['survey For', 'own. survey']],
      [{ question: 'login', screen: '' }, 'Waiting for sign-in.', ['login For', 'own. login']],
      [{ question: 'permission', screen: 'Run tests?' }, 'The agent is waiting for operator permission.', ['permission For']],
      [{ question: 'action', screen: 'Select option' }, 'The agent is waiting for action in agy.', ['action For']],
      [{ question: 'unknown_future_prompt', screen: '' }, 'Its program asks a question of its own.', ['unknown_future_prompt']],
    ]
    for (const [patch, want, forbidden] of cases) {
      const line = stallLine(stall('question', patch), NOW)
      expect(line).toContain(want)
      for (const raw of forbidden) expect(line).not.toContain(raw)
    }
    // Structured question payload: screen is always real screen text, even when the command
    // happens to equal a known key word («update», «trust», «login», «survey», «permission», «action»).
    for (const cmd of ['update', 'trust', 'login', 'survey', 'permission', 'action']) {
      const line = stallLine(stall('question', { question: 'permission', screen: cmd }), NOW)
      expect(line).toContain('The agent is waiting for operator permission.')
      expect(line).toContain(` ${cmd} `)
    }
  })

  it('enforces one waitsForYou rule across title count, aria-live, desktop notifications, TerminalButton and StallWord', async () => {
    const matrix: Array<{
      code: TermStall['code'] | 'none'
      state: TermSession['state']
      counts: boolean
      announces: boolean
      tabWord: string | null
    }> = [
      { code: 'none', state: 'waiting', counts: true, announces: true, tabWord: null },
      { code: 'signin', state: 'waiting', counts: true, announces: true, tabWord: 'sign-in' },
      { code: 'question', state: 'waiting', counts: true, announces: true, tabWord: 'question' },
      { code: 'offline', state: 'waiting', counts: false, announces: false, tabWord: null },
      { code: 'asleep', state: 'waiting', counts: false, announces: false, tabWord: 'asleep' },
      { code: 'draft_stuck', state: 'waiting', counts: false, announces: false, tabWord: 'draft' },
      { code: 'not_running', state: 'shell', counts: false, announces: false, tabWord: 'not running' },
    ]
    const notified: string[] = []
    class FakeNotification {
      static permission = 'granted'
      constructor(title: string) { notified.push(title) }
      onclick: (() => void) | null = null
      close() {}
    }
    vi.stubGlobal('Notification', FakeNotification)
    localStorage.setItem('sp-waiting-notify', '1')
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })

    try {
      for (const row of matrix) {
        cleanup()
        notified.length = 0
        document.title = 'Chats — Slightly Parallel'
        const qc = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
        qc.setQueryData(['terminal', 'state'], { enabled: true })
        const base = { id: 'syn-1', label: 'Synthetic North', state: 'working' as TermSession['state'] } as TermSession
        qc.setQueryData(['terminal', 'sessions'], { sessions: [base], counts: { working: 1, waiting: 0 } })
        render(
          <QueryClientProvider client={qc}>
            <WaitingNotice />
            <TerminalButton />
            <StallWord s={{ stall: row.code === 'none' ? undefined : stall(row.code) }} />
          </QueryClientProvider>,
        )
        await act(async () => {})
        expect(document.title).toBe('Chats — Slightly Parallel')

        // Transition working -> target state with stall code.
        const next = {
          id: 'syn-1', label: 'Synthetic North', state: row.state,
          stall: row.code === 'none' ? undefined : stall(row.code),
        } as TermSession
        await act(async () => {
          qc.setQueryData(['terminal', 'sessions'], {
            sessions: [next],
            counts: { waiting: row.state === 'waiting' ? 1 : 0, shell: row.state === 'shell' ? 1 : 0 },
          })
          await new Promise((r) => setTimeout(r, 0))
        })

        expect(document.title).toBe(row.counts ? '(1) Chats — Slightly Parallel' : 'Chats — Slightly Parallel')
        const btn = screen.getByRole('button')
        if (row.counts) {
          expect(btn.getAttribute('title')).toContain('1 waiting for you')
        } else {
          expect(btn.getAttribute('title')).not.toContain('waiting for you')
        }
        const liveText = document.querySelector('[aria-live="polite"]')?.textContent ?? ''
        if (row.announces) {
          expect(liveText).toContain('Synthetic North')
          expect(notified.length).toBe(1)
        } else {
          expect(liveText).toBe('')
          expect(notified).toEqual([])
        }
        const wordEl = document.querySelector('[data-stall]')
        if (row.tabWord) {
          expect(wordEl).toHaveTextContent(row.tabWord)
        } else {
          expect(wordEl).toBeNull()
        }
      }
    } finally {
      vi.unstubAllGlobals()
      localStorage.removeItem('sp-waiting-notify')
    }
  })

  it('draws one band when the server has no network, and nothing otherwise', () => {
    const { rerender } = render(<OfflineBand downSince="2026-12-17T10:30:00" standing={3} />)
    expect(screen.getByRole('status')).toHaveTextContent(/No network since .* · 3 agents stand still/)
    rerender(<OfflineBand downSince={null} standing={3} />)
    expect(screen.queryByRole('status')).toBeNull()
  })

  it('never throws on Object.prototype keys like __proto__ in legacy or structured question payloads', () => {
    for (const screenText of ['__proto__', 'constructor', 'toString']) {
      const legacy = stallLine({ code: 'question', since: '2026-12-17T10:55:00', screen: screenText, agent_id: 'cc-1' }, NOW)
      expect(legacy).toContain(screenText)
      const structured = stallLine({ code: 'question', question: screenText, since: '2026-12-17T10:55:00', screen: 'Prompt text', agent_id: 'cc-1' }, NOW)
      expect(structured).toContain('Prompt text')
    }
  })

  it('keeps mentions ResumeButton and StateDot free of waiting-for-you / your-turn for offline and asleep stalls', () => {
    for (const code of ['offline', 'asleep'] as const) {
      cleanup()
      const qc = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
      qc.setQueryData(['terminal', 'sessions'], {
        sessions: [{
          id: `t-${code}`, label: `syn-${code}`, agent_id: 'cc-11111111', state: 'waiting',
          stall: stall(code),
        }],
        counts: { waiting: 1 },
      })
      render(
        <QueryClientProvider client={qc}>
          <ResumeButton agent={{ agent_id: 'cc-11111111', tool: 'claude-code', session_ref: 's1', cwd: '/tmp' }} />
          <StateDot state="waiting" stall={stall(code)} size={6} />
        </QueryClientProvider>,
      )
      const btn = screen.getByRole('button', { name: /terminal/i })
      expect(btn.getAttribute('title') ?? '').not.toContain('waiting for you')
      for (const dot of screen.getAllByRole('img')) {
        expect(dot.getAttribute('aria-label') ?? '').not.toContain('your turn')
      }
    }
  })

  it('stops pulsing and drops working colour on StateDot and Aqua Dot for working+offline, working+asleep and working+not_running', () => {
    // Control: unstalled working pulses with STATE_COLOR.working.
    const { container: liveC } = render(<StateDot state="working" size={8} />)
    expect(liveC.querySelector('.animate-ping')).not.toBeNull()
    expect(liveC.innerHTML).toContain(STATE_COLOR.working)
    cleanup()

    for (const [code, aquaCls, label] of [
      ['offline', 'idle', 'no network'],
      ['asleep', 'asleep', 'asleep'],
      ['draft_stuck', 'idle', 'draft'],
      ['not_running', 'idle', 'not running'],
    ] as const) {
      const { container } = render(
        <>
          <StateDot state="working" stall={stall(code)} size={8} />
          <Dot s={{ id: `aq-${code}`, label: `syn-${code}`, state: 'working', stall: stall(code) } as unknown as AquaSession} />
        </>,
      )
      expect(container.querySelector('.animate-ping')).toBeNull()
      expect(container.innerHTML).not.toContain(STATE_COLOR.working)
      const imgs = screen.getAllByRole('img')
      expect(imgs[0]?.getAttribute('aria-label')).toBe(label)
      expect(imgs[1]?.className).toContain(`aq-dot ${aquaCls}`)
      expect(imgs[1]?.className).not.toContain('working')
      cleanup()
    }

    // Sign-in keeps amber waiting appearance (same tone as the tab alert icon), never working colour.
    const { container: signinC } = render(<StateDot state="working" stall={stall('signin')} size={8} />)
    expect(signinC.innerHTML).toContain(STATE_COLOR.waiting)
    expect(signinC.innerHTML).not.toContain(STATE_COLOR.working)
  })

  it('re-translates draft_stuck when switching language from English to Russian', async () => {
    await loadDictionaries()
    setLangForTests('en')
    try {
      const { rerender } = render(<StallWord s={{ stall: stall('draft_stuck') }} />)
      expect(document.querySelector('[data-stall="draft_stuck"]')).toHaveTextContent('draft')
      setLangForTests('ru')
      rerender(<StallWord s={{ stall: stall('draft_stuck') }} />)
      const el = document.querySelector('[data-stall="draft_stuck"]')
      expect(el).toHaveTextContent('черновик')
      expect(el?.getAttribute('title')).toContain('Черновик')
    } finally {
      setLangForTests('en')
    }
  })
})
