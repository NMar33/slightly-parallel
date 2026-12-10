import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import type { LimitReading, Limits } from '../../usage/data'
import { closeDetail, useDetail } from './detail/detailStore'
import { UsageSquare, usageBars } from './UsageSquare'

// The card's rows say «resets … · in …» only while the reset is ahead of now:
// the clock is fixed at the readings' time, as the page's own time words are.
beforeEach(() => { vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date('2026-12-07T12:00:00')) })
afterEach(() => { cleanup(); closeDetail(); vi.unstubAllGlobals(); vi.useRealTimers() })

/** A reading of one window; the times are words the server sends, so no time zone enters. */
const reading = (used: number | null, more: Partial<LimitReading> = {}): LimitReading => ({
  seven_day: { used, resets_at: '2026-12-08T11:05:00', in: '23 h', resets_text: 'Tue 11:05' },
  read_at: '2026-12-07T12:00:00', read_at_text: '12:00', stale: false, expired: false, ...more,
})

const LIMITS: Limits = {
  opencode: reading(81, { stale: true, read_at_text: '10:00' }),
  codex: reading(1),
  'claude-code': {
    ...reading(54),
    five_hour: { used: 92, resets_at: '2026-12-07T15:00:00', in: '3 h', resets_text: '15:00' },
  },
  // A tool whose log gave no window draws no bar.
  other: { read_at: '2026-12-07T12:00:00', stale: false, expired: false },
}

function serve(limits: Limits) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url === '/api/usage/limits') return Response.json({ limits })
    if (url === '/api/settings') return Response.json({ groups: [] })
    return Response.json({}, { status: 404 })
  }))
}

function OpenKind() {
  return <span data-testid="open">{useDetail()?.kind ?? ''}</span>
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><UsageSquare /><OpenKind /></QueryClientProvider>)
}

it('takes each tool\'s tightest window still running, in the tools\' order', () => {
  const bars = usageBars(LIMITS)
  expect(bars.map((b) => [b.tool, b.tightest])).toEqual([
    ['claude-code', { key: 'five_hour', used: 92 }],
    ['codex', { key: 'seven_day', used: 1 }],
    ['opencode', { key: 'seven_day', used: 81 }],
  ])
  const reset = { ...LIMITS.codex!, seven_day: { ...LIMITS.codex!.seven_day!, expired: true } }
  expect(usageBars({ codex: reset })[0]!.tightest).toBeNull()
  expect(usageBars(undefined)).toEqual([])
})

it('draws a bar per tool at the meter\'s thresholds, a stale one muted, and names them all', async () => {
  serve(LIMITS)
  mount()
  const button = await screen.findByRole('button', {
    name: 'Usage: Claude Code 92% of 5 hours, Codex 1% of the week, OpenCode 81% of the week, an old reading from 10:00',
  })
  const bars = [...button.querySelectorAll<HTMLElement>('[data-usage-bar]')]
  expect(bars.map((b) => [b.style.height, b.style.backgroundColor])).toEqual([
    ['92%', 'var(--status-red)'], ['1%', 'var(--status-green)'], ['81%', 'var(--text-secondary)'],
  ])
  expect(bars[2]!.parentElement!.className).toContain('opacity-40')

  fireEvent.mouseEnter(button)
  const card = screen.getByRole('group', { name: 'Usage' })
  expect(card.textContent).toContain('Weekly limit54%resets Tue 11:05 · in 23 h')
  expect(card.textContent).toContain('5-hour limit92%resets 15:00 · in 3 h')
  expect(card.querySelector('[data-usage-tool="opencode"]')!.className).toContain('opacity-60')

  fireEvent.click(button)
  expect(screen.getByTestId('open').textContent).toBe('usage')
  fireEvent.click(button)
  expect(screen.getByTestId('open').textContent).toBe('')
})

it('is gone when no tool reports limits', async () => {
  serve({ other: LIMITS.other! })
  const { container } = mount()
  await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledWith('/api/usage/limits', expect.anything()))
  expect(container.querySelector('[data-usage-square]')).toBeNull()
})
