import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'

import { EMPTY_FACTS, monthGrid, type CalSession, type CalTask, type DayItem } from '../model'
import { DayPanel, MonthGrid } from './parts'

/**
 * The month and the day take everything through props: a host other than
 * the Calendar page renders them from its own state, without a URL hash.
 * Days are ISO strings throughout, so nothing here depends on the zone.
 */
const task = (id: string, due: string): CalTask => ({
  id, title: `task ${id}`, project: 'alpha', status: 'todo', priority: '', assignee: '', created: '', due, planned: '',
  resurface: '', done: '', archived: false, sprint_id: '', milestone_id: '', tags: '',
})
const due = (t: CalTask): DayItem => ({ kind: 'task', why: 'due', task: t, id: t.id, title: t.title })
const ses = (id: string): CalSession => ({
  id, project: 'alpha', agent_id: `cc-${id}`, date: '2026-09-15', start: '10:00', end: '10:20',
  minutes: 20, turns: 3, l1: `chat ${id}`, git: { commits: 0, files: 0, add: 0, del: 0 },
})
const handlers = { onTask: vi.fn(), onEntry: vi.fn(), onMilestone: vi.fn() }

function month(over: Partial<Parameters<typeof MonthGrid>[0]> = {}) {
  const props = {
    weeks: monthGrid('2026-09'), month: '2026-09', today: '2026-09-10', sel: '',
    byDay: new Map([['2026-09-15', [due(task('a', '2026-09-15'))]]]),
    days: { '2026-09-15': { ...EMPTY_FACTS, sessions: 1 } }, max: { sessions: 1, commits: 0, lines: 0, hours: 0 },
    showFacts: true, sprints: [], onPick: vi.fn(), ...handlers, ...over,
  }
  render(<MonthGrid {...props} />)
}

describe('the month grid from props alone', () => {
  it('draws every day of the weeks it is given, the items on them and the picked day', () => {
    month({ sel: '2026-09-15' })
    const cells = screen.getAllByRole('button', { pressed: false }).concat(screen.getAllByRole('button', { pressed: true }))
    // September 2026 starts on a Tuesday: five Monday-first weeks.
    expect(cells).toHaveLength(35)
    const picked = screen.getByRole('button', { pressed: true })
    expect(picked).toHaveAccessibleName('2026-09-15, 1 item')
    expect(within(picked).getByText('task a')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '2026-08-31' })).toHaveClass('opacity-50')
  })

  it('calls back with the day picked, by click and by key, and leaves the choice to the host', () => {
    const onPick = vi.fn()
    month({ onPick })
    fireEvent.click(screen.getByRole('button', { name: '2026-09-03' }))
    fireEvent.keyDown(screen.getByRole('button', { name: '2026-09-04' }), { key: 'Enter' })
    expect(onPick.mock.calls).toEqual([['2026-09-03'], ['2026-09-04']])
    // Nothing is picked until the host says so.
    expect(screen.queryByRole('button', { pressed: true })).toBeNull()
  })

  it('gives Tab one day, the picked one, and walks the days by the arrows without the page hearing them', () => {
    const page = vi.fn()
    window.addEventListener('keydown', page)
    month({ sel: '2026-09-15' })
    const tabbable = screen.getAllByRole('button').filter((b) => b.hasAttribute('data-day') && b.tabIndex === 0)
    expect(tabbable.map((b) => b.dataset.day)).toEqual(['2026-09-15'])
    const at = (day: string) => document.querySelector<HTMLElement>(`[data-day="${day}"]`)!
    at('2026-09-15').focus()
    fireEvent.keyDown(at('2026-09-15'), { key: 'ArrowRight' })
    expect(document.activeElement).toBe(at('2026-09-16'))
    fireEvent.keyDown(at('2026-09-16'), { key: 'ArrowUp' })
    expect(document.activeElement).toBe(at('2026-09-09'))
    fireEvent.keyDown(at('2026-09-09'), { key: 'ArrowDown' })
    // The Tab stop follows: Shift+Tab back into the grid lands on the day last left.
    expect(at('2026-09-16').tabIndex).toBe(0)
    expect(at('2026-09-15').tabIndex).toBe(-1)
    fireEvent.keyDown(at('2026-09-16'), { key: 'ArrowLeft' })
    expect(document.activeElement).toBe(at('2026-09-15'))
    expect(page).not.toHaveBeenCalled()
    window.removeEventListener('keydown', page)
  })

  it('gives the Tab stop back to the picked day when the host picks one (its «today»), not the day the keys last left', () => {
    const props = {
      weeks: monthGrid('2026-09'), month: '2026-09', today: '2026-09-10', byDay: new Map(), days: {},
      max: { sessions: 0, commits: 0, lines: 0, hours: 0 }, showFacts: false, sprints: [], onPick: vi.fn(), ...handlers,
    }
    const { rerender } = render(<MonthGrid {...props} sel="2026-09-15" />)
    const at = (day: string) => document.querySelector<HTMLElement>(`[data-day="${day}"]`)!
    at('2026-09-15').focus()
    fireEvent.keyDown(at('2026-09-15'), { key: 'ArrowRight' })
    expect(at('2026-09-16').tabIndex).toBe(0)
    rerender(<MonthGrid {...props} sel="2026-09-10" />)
    expect(at('2026-09-10').tabIndex).toBe(0)
    expect(at('2026-09-16').tabIndex).toBe(-1)
  })

  it('gives Tab today when no day is picked, and Enter on an item opens the item, not the day', () => {
    const onPick = vi.fn()
    month({ onPick })
    expect(document.querySelector<HTMLElement>('[data-day="2026-09-10"]')!.tabIndex).toBe(0)
    fireEvent.keyDown(screen.getByText('task a'), { key: 'Enter' })
    expect(onPick).not.toHaveBeenCalled()
  })

  it('opens a task through the host and does not pick its day', () => {
    const onPick = vi.fn()
    month({ onPick })
    fireEvent.click(screen.getByText('task a'))
    expect(handlers.onTask).toHaveBeenCalledWith(expect.objectContaining({ id: 'a' }))
    expect(onPick).not.toHaveBeenCalled()
  })
})

describe('the picked day from props alone', () => {
  const panel = (onSession?: (s: CalSession) => void) => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const onClose = vi.fn()
    render(<QueryClientProvider client={qc}><MemoryRouter>
      <DayPanel day="2026-09-15" today="2026-09-10" project="alpha" projects={['alpha']} items={[due(task('a', '2026-09-15'))]}
        facts={undefined} sessions={[ses('s1')]} onClose={onClose} onNewTask={vi.fn()} onNewEntry={vi.fn()} onNewMilestone={vi.fn()}
        onSession={onSession} {...handlers} />
    </MemoryRouter></QueryClientProvider>)
    return { onClose }
  }

  it('shows the day and hands its chat to the host when asked', () => {
    const onSession = vi.fn()
    const { onClose } = panel(onSession)
    const day = screen.getByRole('complementary', { name: 'Day 2026-09-15' })
    expect(within(day).getByText('task a')).toBeInTheDocument()
    fireEvent.click(within(day).getByRole('button', { name: /chat s1/ }))
    expect(onSession).toHaveBeenCalledWith(expect.objectContaining({ id: 's1' }))
    fireEvent.click(within(day).getByRole('button', { name: 'Close the day' }))
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('links each chat to its page when no host takes it', () => {
    panel()
    expect(screen.getByRole('link', { name: /chat s1/ })).toHaveAttribute('href', '/sessions#sel=s1')
  })
})
