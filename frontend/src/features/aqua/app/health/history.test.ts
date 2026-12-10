import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { MINUTE_MS } from '../../../../utils/dateUtils'
import { postJson } from '../../../../lib/getJson'
import { DAY_KEY, didIt, finishBreak, flushDay, freshDay, getHealth, resetHealthStore, startBreak, startHealthHistory, tick } from './healthModel'
import { HISTORY_URL, historyWriter, summarize } from './history'

vi.mock('../../../../lib/getJson', () => ({ postJson: vi.fn(() => Promise.resolve({})) }))

const start = new Date(2026, 3, 5, 10).getTime()
let now: number
const writes = () => vi.mocked(postJson).mock.calls.filter(([url]) => url === HISTORY_URL)
let stop: (() => void) | undefined

beforeEach(() => {
  localStorage.clear()
  vi.clearAllMocks()
  now = start
  resetHealthStore(() => now)
})
afterEach(() => stop?.())

describe('publishing the window’s health day', () => {
  it('batches work and sends the counters on each meaningful break transition', () => {
    stop = startHealthHistory()
    for (let m = 0; m <= 12; m++) { now = start + m * MINUTE_MS; tick(now) }
    expect(writes().map(([, d]) => d)).toMatchObject([{ green_min: 5 }, { green_min: 10 }])
    startBreak()
    now += 3 * MINUTE_MS
    finishBreak()
    expect(writes().at(-1)?.[1]).toMatchObject({ stretches: 1, longest_min: 12, breaks: 1, break_min: 3 })
    now += MINUTE_MS
    tick(now)
    expect(summarize(getHealth().d)).toMatchObject({ green_min: 13, longest_min: 12, stretches: 2 })
  })

  it('splits a stretch at local midnight and uploads the finished day', () => {
    now = new Date(2026, 3, 5, 23, 59).getTime()
    stop = startHealthHistory()
    tick(now)
    now += 2 * MINUTE_MS
    tick(now)
    expect(writes()[0]?.[1]).toMatchObject({ date: '2026-04-05', longest_min: 1, green_min: 1 })
    expect(summarize(getHealth().d)).toMatchObject({ date: '2026-04-06', green_min: 1, longest_min: 1, stretches: 1 })
  })

  it('recovers a previous date if the window was closed at midnight', () => {
    tick(now)
    now += MINUTE_MS
    tick(now)
    flushDay()
    now = new Date(2026, 3, 6, 10).getTime()
    resetHealthStore(() => now)
    stop = startHealthHistory()
    expect(writes()[0]?.[1]).toMatchObject({ date: '2026-04-05', green_min: 1 })
  })

  it('retries an unconfirmed final day after reopening', async () => {
    vi.mocked(postJson).mockRejectedValueOnce(new Error('offline'))
    const day = { ...freshDay(now), wk: 6, peak: 6, stretches: 1 }
    historyWriter()(day, now, true, true)
    await Promise.resolve()
    historyWriter()(freshDay(now + 24 * 60 * MINUTE_MS), now, true)
    expect(writes()).toHaveLength(2)
    expect(writes()[1]).toEqual(writes()[0])
    await Promise.resolve()
    expect(Object.keys(localStorage)).toEqual([])
  })
})

it('drops night and long idle gaps, keeps a three-hour break and does not duplicate it', () => {
  now = new Date(2026, 3, 5, 22).getTime()
  stop = startHealthHistory()
  tick(now)
  now += MINUTE_MS
  tick(now)
  now = new Date(2026, 3, 6, 0, 10).getTime()
  tick(now)
  expect(getHealth().d.breaks).toEqual([])
  expect(writes().some(([, body]) => (body as { breaks: number }).breaks > 0)).toBe(false)
  now += 181 * MINUTE_MS
  tick(now)
  expect(getHealth().d.breaks).toEqual([])
  now += 180 * MINUTE_MS
  tick(now)
  tick(now)
  expect(summarize(getHealth().d)).toMatchObject({ breaks_version: 2, breaks: 1, break_min: 180 })
})

it('recomputes a saved day from its individual breaks, including explicit breaks', () => {
  const day = freshDay(start)
  const midnight = new Date(2026, 3, 5).getTime()
  day.breaks = [
    { at: midnight - 10 * MINUTE_MS, len: 20, reset: true, idle: true },
    { at: start, len: 181, reset: true },
    { at: start, len: 10, reset: true, idle: true },
    { at: start, len: 15, reset: true },
  ]
  expect(summarize(day)).toMatchObject({ breaks_version: 2, breaks: 2, break_min: 25 })
})

it('assigns distinct event ids across windows while keeping retries and reloads idempotent', () => {
  stop = startHealthHistory()
  for (let m = 0; m <= 45; m++) { now = start + m * MINUTE_MS; tick(now) }
  didIt()
  const firstPost = writes().at(-1)?.[1] as { actions: Record<string, number>; action_events?: Record<string, string[]> }
  expect(firstPost.actions).toEqual({ water: 1 })
  const firstId = firstPost.action_events?.water?.[0]
  expect(typeof firstId).toBe('string')
  expect(firstId!.length).toBeGreaterThan(0)

  // Reloading the window from stored localStorage keeps the exact same action event id.
  flushDay()
  stop()
  vi.mocked(postJson).mockClear()
  resetHealthStore(() => now)
  stop = startHealthHistory()
  tick(now)
  const reloadedPost = writes().at(-1)?.[1] as { action_events?: Record<string, string[]> }
  expect(reloadedPost?.action_events?.water).toEqual([firstId])

  // A second independent window marking water at the exact same timestamp mints a distinct event id.
  stop()
  localStorage.clear()
  vi.mocked(postJson).mockClear()
  now = start
  resetHealthStore(() => now)
  stop = startHealthHistory()
  for (let m = 0; m <= 45; m++) { now = start + m * MINUTE_MS; tick(now) }
  didIt()
  const secondId = (writes().at(-1)?.[1] as { action_events?: Record<string, string[]> })?.action_events?.water?.[0]
  expect(secondId).toBeTruthy()
  expect(secondId).not.toBe(firstId)
})

it('does not turn legacy pre-upgrade marks into new events when upgrading without new actions', () => {
  // Pre-upgrade localStorage had water: 1 in done without any id field.
  localStorage.setItem(DAY_KEY, JSON.stringify({
    ...freshDay(now),
    wk: 45,
    done: [{ at: now - 5 * MINUTE_MS, act: 'water' }],
  }))
  resetHealthStore(() => now)
  expect(getHealth().d.done).toEqual([{ at: now - 5 * MINUTE_MS, act: 'water' }])
  expect(getHealth().d.done[0]?.id).toBeUndefined()

  // Syncing after upgrade with NO new actions reports the legacy baseline count without action_events.
  stop = startHealthHistory()
  tick(now)
  const upgradeSync = writes().at(-1)?.[1] as { actions: Record<string, number>; action_events?: Record<string, string[]> }
  expect(upgradeSync.actions).toEqual({ water: 1 })
  expect(upgradeSync.action_events).toBeUndefined()

  // Reloading again without new actions still leaves the legacy mark un-id'd.
  flushDay()
  stop()
  resetHealthStore(() => now)
  expect(getHealth().d.done[0]?.id).toBeUndefined()

  // A new post-upgrade action receives an event id, while the inherited mark remains the baseline.
  stop = startHealthHistory()
  for (let m = 1; m <= 45; m++) { now = start + m * MINUTE_MS; tick(now) }
  didIt()
  expect(getHealth().d.done).toHaveLength(2)
  expect(getHealth().d.done[0]?.id).toBeUndefined()
  const newId = getHealth().d.done[1]?.id
  expect(typeof newId).toBe('string')
  const afterNewAction = writes().at(-1)?.[1] as { actions: Record<string, number>; action_events?: Record<string, string[]> }
  expect(afterNewAction.actions).toEqual({ water: 2 })
  expect(afterNewAction.action_events).toEqual({ water: [newId] })
})

it('recovers immediately on the next tick after a dropped send and skips damaged pending keys', async () => {
  vi.mocked(postJson).mockClear()
  localStorage.setItem('sp-term-health-pending:corrupt', '{broken')
  const validPending = summarize({ ...freshDay(now - 24 * 60 * MINUTE_MS), wk: 10, stretches: 1 })
  localStorage.setItem('sp-term-health-pending:valid', JSON.stringify(validPending))
  vi.mocked(postJson).mockRejectedValueOnce(new Error('connection dropped'))
  const writer = historyWriter()
  expect(localStorage.getItem('sp-term-health-pending:corrupt')).toBeNull()
  const day = { ...freshDay(now), wk: 45, done: [{ id: 'evt-drop-1', at: now, act: 'water' as const }] }
  writer(day, now, true)
  await Promise.resolve()
  // Next unforced tick 15s later retries immediately instead of waiting 5 minutes, using the exact same event id.
  writer(day, now + 15_000, false)
  const dayWrites = writes().filter(([, body]) => (body as { date: string }).date === day.date)
  expect(dayWrites).toHaveLength(2)
  expect(dayWrites[1]?.[1]).toEqual(dayWrites[0]?.[1])
  expect((dayWrites[1]?.[1] as { action_events?: Record<string, string[]> }).action_events).toEqual({ water: ['evt-drop-1'] })
})
