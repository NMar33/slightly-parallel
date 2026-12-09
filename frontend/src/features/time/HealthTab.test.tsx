import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { HealthTab } from './HealthTab'
import type { HealthDay } from '../aqua/app/health/history'

vi.mock('../../hooks/useElementWidth', () => ({ useElementWidth: () => [null, 500] }))

const now = new Date(2026, 3, 15, 15).getTime()
const day: HealthDay = {
  date: '2026-04-15', green_min: 40, yellow_min: 5, red_min: 1, stretches: 2, stretch_min: 46,
  longest_min: 30, breaks_version: 2, breaks: 1, break_min: 5, actions: { water: 1 },
}

function open(days: HealthDay[]) {
  const qc = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  qc.setQueryData(['time-health-days'], { days })
  const entries = [{ id: 'example', project: 'desk', started_at: '2026-04-15T10:00:00', ended_at: '2026-04-15T12:00:00', share_pct: 50 }]
  return render(<QueryClientProvider client={qc}>
    <HealthTab entries={entries} nowMs={now} timeError={false} retryTime={vi.fn()} />
  </QueryClientProvider>)
}

describe('work and breaks', () => {
  it('uses attributed timer time, the daily peak and only the last seven days for totals', () => {
    open([{ ...day, date: '2026-04-08', longest_min: 200 }, day])
    const time = screen.getByRole('slider', { name: 'Work time' })
    const activity = screen.getByRole('slider', { name: 'Physical activity' })
    expect(time).toHaveAttribute('aria-valuemax', '28')
    expect(screen.getByText('4h 00m')).toBeInTheDocument()
    expect(within(screen.getByRole('figure').querySelector('figcaption')!).queryByText('15 Apr')).toBeNull()
    fireEvent.focus(time)
    expect(time).toHaveAttribute('aria-valuetext', expect.stringContaining('Time worked 1h 00m'))
    expect(activity).toHaveAttribute('aria-valuetext', expect.stringContaining('Longest stretch 30m'))
    const longest = screen.getByRole('button', { name: 'Longest stretch' })
    fireEvent.click(longest)
    expect(longest).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByText('23m')).toBeInTheDocument()
    expect(screen.getByText('Average stretch').parentElement).toHaveTextContent('23m')
    expect(screen.getByText('Longest stretch', { selector: 'div' }).parentElement).toHaveTextContent('30m')
    fireEvent.keyDown(activity, { key: 'ArrowLeft' })
    expect(time).toHaveAttribute('aria-valuetext', expect.stringContaining('14 Apr · Time worked 0m · Longest stretch —'))
    expect(activity.getAttribute('aria-valuetext')).toBe(time.getAttribute('aria-valuetext'))
  })

  it('distinguishes no history from an observed week with zero breaks', () => {
    const first = open([])
    expect(within(screen.getByText('Breaks').parentElement!).getByText('—')).toBeInTheDocument()
    const time = screen.getByRole('slider', { name: 'Work time' })
    fireEvent.focus(time)
    expect(time).toHaveAttribute('aria-valuetext', expect.stringContaining('Yellow and red zones —'))
    first.unmount()
    open([{ ...day, breaks: 0, break_min: 0 }])
    expect(within(screen.getByText('Breaks').parentElement!).getByText('0')).toBeInTheDocument()
  })

  it('mutes metrics with no positive day and shows markers only on the selected day', () => {
    open([{ ...day, yellow_min: 0, red_min: 0 }])
    const zones = screen.getByRole('button', { name: 'Yellow and red zones' })
    expect(zones).toBeDisabled()
    expect(zones).toHaveAttribute('title', 'No data in these weeks')
    const time = screen.getByRole('slider', { name: 'Work time' })
    expect(time.querySelector('path[stroke="var(--status-amber)"]')).toBeNull()
    expect(time.querySelectorAll('circle')).toHaveLength(0)
    const longest = screen.getByRole('button', { name: 'Longest stretch' })
    expect(longest).toHaveTextContent('30m · 15 Apr')
    fireEvent.click(longest)
    expect(longest).not.toHaveTextContent('30m')
    fireEvent.click(longest)
    fireEvent.focus(time)
    expect(time.querySelectorAll('circle')).toHaveLength(2)
    expect(zones).toHaveTextContent('0m')
  })
})
