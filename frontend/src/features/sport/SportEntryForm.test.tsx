import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { postJson } from '../../lib/getJson'
import { setLangForTests } from '../../i18n'
import { SportEntryForm } from './SportEntryForm'
import type { Exercise, SportDay } from './sportModel'

vi.mock('../../lib/getJson', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/getJson')>(), postJson: vi.fn(),
}))

const exercise: Exercise = { id: 'press', name: 'Press', group: 'strength', input_kind: 'reps',
  weight_kind: 'weight_only', daily_goal: null, rate: 1, hidden: false }
const day: SportDay = {
  day: '2031-04-14', exercises: [exercise], settings: { daily_goal: null, body_weight: null },
  last_exercise: 'press', entries: [], units_by_day: { '2031-04-14': 30 }, units_history: { '2031-04-14': 30 },
  stats: { press: { today: 30, week: 30, best_set: 10, best_day: 30, volume_today: 600, volume_week: 600, best_load: { kg: 20, reps: 10 } } },
  latest: { press: { at: '2031-04-13T08:00:00', id: 'last', exercise: 'press', sets: [10, 10, 10],
    weight: 20, body_weight: null, weight_kind: 'weight_only', minutes: null, units: 30 } },
}
afterEach(() => { vi.clearAllMocks(); setLangForTests('en') })

it('marks and focuses the first invalid field before sending any sets', async () => {
  render(<SportEntryForm data={{ ...day, latest: {} }} />)
  const record = screen.getByRole('button', { name: 'Record' })
  const weight = screen.getByLabelText('Weight (kg)')
  const reps = screen.getByLabelText('Reps')
  expect(record.closest('form')).toHaveAttribute('novalidate')
  fireEvent.click(record)
  expect(weight).toHaveFocus()
  expect(weight).toHaveAttribute('aria-invalid', 'true')
  expect(weight).toHaveAccessibleDescription(screen.getByRole('alert').textContent!)
  fireEvent.change(weight, { target: { value: '2.5' } })
  fireEvent.change(reps, { target: { value: '6, 0' } })
  fireEvent.click(record)
  expect(reps).toHaveFocus()
  expect(screen.getByRole('alert')).toHaveTextContent('Enter positive whole repetitions')
  expect(postJson).not.toHaveBeenCalled()
  fireEvent.change(reps, { target: { value: '6, 4' } })
  fireEvent.click(record)
  await screen.findByText('Sets recorded.')
  expect(screen.queryByRole('alert')).toBeNull()
})

it('reports an invalid hold inline in the Russian timer card', () => {
  setLangForTests('ru')
  render(<SportEntryForm compact data={{ ...day, latest: {}, exercises: [{ ...exercise, input_kind: 'duration', weight_kind: 'none' }] }} />)
  const field = screen.getByRole('textbox')
  fireEvent.change(field, { target: { value: '1:60' } })
  fireEvent.click(screen.getByRole('button', { name: 'Записать' }))
  expect(field).toHaveFocus()
  expect(field).toHaveAccessibleDescription('Введите длительность подходов через запятую в формате м:сс.')
  expect(postJson).not.toHaveBeenCalled()
})

it('checks minutes and distance separately and accepts decimal commas', async () => {
  render(<SportEntryForm data={{ ...day, latest: {}, exercises: [{ ...exercise, input_kind: 'distance_time', weight_kind: 'none' }] }} />)
  const record = screen.getByRole('button', { name: 'Record' })
  const minutes = screen.getByLabelText('Minutes')
  const km = screen.getByLabelText('Kilometres')
  fireEvent.change(minutes, { target: { value: '1e3' } })
  fireEvent.click(record)
  expect(minutes).toHaveFocus()
  fireEvent.change(minutes, { target: { value: '5,5' } })
  fireEvent.change(km, { target: { value: '1000001' } })
  fireEvent.click(record)
  expect(km).toHaveFocus()
  expect(postJson).not.toHaveBeenCalled()
  fireEvent.change(km, { target: { value: '0,75' } })
  fireEvent.click(record)
  await screen.findByText('Sets recorded.')
  expect(postJson).toHaveBeenCalledWith('/api/time/sport/entries', expect.objectContaining({ values: '5.5', km: 0.75 }))
})

it('repeats the previous set group in one click and announces the write', async () => {
  render(<SportEntryForm data={day} />)
  expect((screen.getByLabelText('Reps') as HTMLInputElement).value).toBe('10, 10, 10')
  expect((screen.getByLabelText('Weight (kg)') as HTMLInputElement).value).toBe('20')
  fireEvent.click(screen.getByRole('button', { name: 'Record' }))
  await screen.findByText('Sets recorded.')
  expect(postJson).toHaveBeenCalledWith('/api/time/sport/entries', {
    exercise: 'press', values: '10, 10, 10', weight: 20, km: null, request_id: expect.any(String),
  })
})

it('shows both cardio fields and clears the previous exercise’s weight', () => {
  render(<SportEntryForm data={{ ...day, exercises: [...day.exercises, { ...exercise, id: 'run', name: 'Run', input_kind: 'distance_time', weight_kind: 'none' }] }} />)
  fireEvent.change(screen.getByLabelText('Exercise'), { target: { value: 'run' } })
  expect(screen.getByLabelText('Minutes')).toBeTruthy()
  expect(screen.getByLabelText('Kilometres')).toBeTruthy()
  expect(screen.queryByLabelText('Weight (kg)')).toBeNull()
})

it.each([['', null], ['20', 20]])('accepts optional added weight %s with no known body weight', async (input, expected) => {
  render(<SportEntryForm compact data={{ ...day, exercises: [{ ...exercise, weight_kind: 'bodyweight' }], latest: {} }} />)
  const weight = screen.getByLabelText('Optional added weight (kg)') as HTMLInputElement
  expect(weight.required).toBe(false)
  fireEvent.change(weight, { target: { value: input } })
  fireEvent.change(screen.getByLabelText('Reps'), { target: { value: '10, 10, 10' } })
  fireEvent.click(screen.getByRole('button', { name: 'Record' }))
  await screen.findByText('Sets recorded.')
  expect(postJson).toHaveBeenCalledWith('/api/time/sport/entries', expect.objectContaining({ weight: expected, values: '10, 10, 10' }))
})
