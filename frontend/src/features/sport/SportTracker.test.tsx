import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { getJson, postJson } from '../../lib/getJson'
import { SportTracker } from './SportTracker'
import type { SportDay } from './sportModel'

vi.mock('../../hooks/useElementWidth', () => ({ useElementWidth: () => [null, 500] }))
vi.mock('../../lib/getJson', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/getJson')>(), getJson: vi.fn(), postJson: vi.fn(),
}))

const data: SportDay = {
  day: '2031-04-14', settings: { body_weight: null, daily_goal: 80 },
  exercises: [{ id: 'ex', name: 'Plank', group: 'static', rate: 10, daily_goal: 60,
    input_kind: 'duration', weight_kind: 'none', hidden: false }],
  stats: { ex: { today: 45, week: 105, best_set: 60, best_day: 60, volume_today: null, volume_week: null, best_load: null } },
  units_history: { '2031-03-31': 30, '2031-04-13': 10, '2031-04-14': 7.5 },
  units_by_day: { '2031-04-13': 10, '2031-04-14': 7.5 }, latest: {}, entries: [], last_exercise: null,
}

afterEach(() => vi.resetAllMocks())

it('opens one progress chart, reports the training measure and closes on Escape or a second click', async () => {
  const days = ['2031-02-24','2031-03-03','2031-03-10','2031-03-17','2031-03-24','2031-03-31','2031-04-07','2031-04-14']
  const row = { measure: 'duration' as const, days: [{ day: '2031-04-07', best: 60, record: false }, { day: '2031-04-14', best: 90, record: true }],
    weeks: days.map(start => ({ start, value: 90, volume: 180, pace: null })), best: 90, month_best: 45, last_record: '2031-04-14', streak: 2, change_pct: 12 }
  const second = { ...data.exercises[0]!, id: 'balance', name: 'Balance' }
  vi.mocked(getJson).mockResolvedValue({ ...data, exercises: [...data.exercises, second], progress: { ex: row, balance: row },
    stats: { ...data.stats, balance: data.stats.ex } })
  render(<SportTracker />)
  const first = await screen.findByRole('button', { name: 'Progress for Plank' })
  fireEvent.click(first)
  expect(screen.getByRole('figure', { name: 'Progress for Plank' })).toHaveTextContent('Best now: 1:30')
  const secondButton = screen.getByRole('button', { name: 'Progress for Balance' })
  fireEvent.click(secondButton)
  expect(screen.queryByRole('figure', { name: 'Progress for Plank' })).toBeNull()
  fireEvent.keyDown(screen.getByRole('slider'), { key: 'Escape' })
  expect(screen.queryByRole('figure')).toBeNull()
  expect(secondButton).toHaveFocus()
  fireEvent.click(first)
  fireEvent.click(first)
  expect(first).toHaveAttribute('aria-expanded', 'false')
  expect(getJson).toHaveBeenCalledTimes(1)
})

it.each([0, 1])('shows a sentence instead of a chart for %i recorded days', async count => {
  const progress = { measure: 'duration' as const, weeks: [{ start: '2031-04-14', value: count ? 60 : null, volume: count ? 60 : null, pace: null }],
    days: count ? [{ day: '2031-04-14', best: 60, record: false }] : [], best: null, month_best: null,
    last_record: null, streak: count, change_pct: null }
  vi.mocked(getJson).mockResolvedValue({ ...data, progress: { ex: progress } })
  render(<SportTracker />)
  const button = await screen.findByRole('button', { name: 'Progress for Plank' })
  const row = button.closest('tr')!
  expect(within(row).getAllByRole('cell')[0]).toHaveTextContent(/^—$/)
  expect(row.querySelector('svg[role="img"]')).toBeNull()
  fireEvent.click(button)
  expect(screen.getByText(count ? 'One day recorded. The chart starts with the second day.' : 'Record this exercise on two days to see its chart.')).toBeVisible()
  expect(screen.queryByRole('slider')).toBeNull()
  fireEvent.keyDown(button, { key: 'Escape' })
  expect(button).toHaveAttribute('aria-expanded', 'false')
})

it('groups stats by exercise type, shares the week, and reloads once on focus', async () => {
  vi.mocked(getJson).mockResolvedValue(data)
  const week = vi.fn()
  const history = vi.fn()
  render(<SportTracker onWeekUnits={week} onHistory={history} />)
  const table = await screen.findByRole('table')
  expect(within(table).getByText('Static holds')).toBeTruthy()
  expect(within(table).getByText('1:45')).toBeTruthy()
  await waitFor(() => {
    expect(week).toHaveBeenLastCalledWith(17.5)
    expect(history).toHaveBeenLastCalledWith({ units: data.units_history, goal: 80 })
  })
  expect(getJson).toHaveBeenCalledTimes(1)
  act(() => window.dispatchEvent(new Event('focus')))
  await waitFor(() => expect(getJson).toHaveBeenCalledTimes(2))
})

it('saves a custom exercise with its rate, input, group, weight type and goal', async () => {
  vi.mocked(getJson).mockResolvedValue(data)
  render(<SportTracker />)
  fireEvent.click(await screen.findByRole('button', { name: 'Add exercise' }))
  const form = screen.getByRole('form', { name: 'Add exercise' })
  expect(form).toHaveAttribute('novalidate')
  fireEvent.click(within(form).getByRole('button', { name: 'Save' }))
  expect(within(form).getByLabelText('Exercise name')).toHaveFocus()
  expect(within(form).getByRole('alert')).toHaveTextContent('Enter an exercise name.')
  const nameField = within(form).getByLabelText('Exercise name')
  expect(nameField.closest('label')?.nextElementSibling).toBe(within(form).getByRole('alert'))
  expect(nameField).toHaveAccessibleName('Exercise name')
  fireEvent.change(within(form).getByLabelText('Exercise name'), { target: { value: 'Press' } })
  const group = within(form).getByRole('radiogroup', { name: 'Exercise group' })
  fireEvent.click(within(group).getByRole('radio', { name: 'New group…' }))
  fireEvent.submit(form)
  expect(within(form).getByLabelText('Group name')).toHaveFocus()
  fireEvent.change(within(form).getByLabelText('Group name'), { target: { value: 'Bedroom' } })
  fireEvent.click(within(form).getByRole('radio', { name: 'External weight only' }))
  fireEvent.change(within(form).getByLabelText('Units per repetition'), { target: { value: '2' } })
  fireEvent.change(within(form).getByLabelText('Goal (repetitions)'), { target: { value: '2.5' } })
  fireEvent.submit(form)
  expect(within(form).getByLabelText('Goal (repetitions)')).toHaveFocus()
  expect(within(form).getByRole('alert')).toHaveTextContent('whole-number goal')
  expect(postJson).not.toHaveBeenCalled()
  fireEvent.change(within(form).getByLabelText('Goal (repetitions)'), { target: { value: '30' } })
  vi.mocked(postJson).mockRejectedValueOnce(new Error('dropped'))
  fireEvent.submit(form)
  await waitFor(() => expect(within(form).getByRole('alert')).toHaveTextContent('Could not save'))
  const firstCall = vi.mocked(postJson).mock.calls[0]
  expect(firstCall?.[0]).toBe('/api/time/sport/exercises')
  const reqId = (firstCall?.[1] as { request_id?: string }).request_id
  expect(reqId).toMatch(/^[0-9a-f]{32}$/)
  fireEvent.submit(form)
  await waitFor(() => expect(screen.queryByRole('form', { name: 'Add exercise' })).toBeNull())
  expect(postJson).toHaveBeenLastCalledWith('/api/time/sport/exercises', { name: 'Press', group: 'Bedroom',
    input_kind: 'reps', weight_kind: 'weight_only', rate: 2, daily_goal: 30, hidden: false, request_id: reqId })
})

it('marks invalid personal settings and saves an empty optional weight', async () => {
  vi.mocked(getJson).mockResolvedValue(data)
  render(<SportTracker />)
  fireEvent.click(await screen.findByText('Sport settings'))
  const weight = screen.getByLabelText('Body weight (kg)')
  const form = weight.closest('form')!
  const goal = within(form).getByLabelText('Daily activity goal')
  fireEvent.change(weight, { target: { value: '0' } })
  fireEvent.submit(form)
  expect(weight).toHaveFocus()
  expect(weight).toHaveAttribute('aria-invalid', 'true')
  fireEvent.change(weight, { target: { value: '' } })
  fireEvent.change(goal, { target: { value: '-1' } })
  fireEvent.submit(form)
  expect(goal).toHaveFocus()
  expect(postJson).not.toHaveBeenCalled()
  fireEvent.change(goal, { target: { value: '50' } })
  fireEvent.submit(form)
  await screen.findByText('Saved')
  expect(postJson).toHaveBeenCalledWith('/api/time/sport/settings', { body_weight: null, daily_goal: 50 })
})
