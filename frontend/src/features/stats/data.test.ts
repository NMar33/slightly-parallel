import { afterEach, describe, expect, it, vi } from 'vitest'

import { cut, summary, type TaskStat } from './data'

const row = (done_at: string) => ({ project: 'p', done: true, done_at } as unknown as TaskStat)

afterEach(() => { vi.useRealTimers(); vi.unstubAllEnvs() })

describe('cut', () => {
  it('counts the period in local days, not UTC ones', () => {
    // East of UTC, so a UTC day differs from the local one in the morning.
    vi.stubEnv('TZ', 'Australia/Sydney')
    expect(new Date(2026, 9, 5).getTimezoneOffset()).toBe(-660)
    vi.useFakeTimers()
    // 08:00 local on 5 October: east of UTC it is still 4 October there.
    vi.setSystemTime(new Date(2026, 9, 5, 8, 0))
    const rows = [row('2026-09-04T10:00:00'), row('2026-09-05T10:00:00')]
    expect(cut(rows, { project: '', period: '30' }).map((r) => r.done_at)).toEqual(['2026-09-05T10:00:00'])
  })
})

describe('summary', () => {
  it('tracks missing Git counts separately from zero (tk_075170f1)', () => {
    const base = {
      id: 'tk_1', title: 't', project: 'p', status: 'done', done: true, sprint_id: '',
      created: '', first: '', done_at: '2026-09-05T10:00:00', lead_hours: 2, work_hours: 1,
      messages: 4, chats: 1, minutes: 10, agents: [], closed: '#done' as const, stretch: 'done' as const,
      reopened: 0, reports: 1,
    }
    const allMissing = summary([
      { ...base, id: 'tk_1', commits: null, files: null, add: null, del: null },
      { ...base, id: 'tk_2', commits: null, files: null, add: null, del: null },
    ])
    expect(allMissing.commits).toBeNull()
    expect(allMissing.commitsMissing).toBe(2)

    const partial = summary([
      { ...base, id: 'tk_1', commits: null, files: null, add: null, del: null },
      { ...base, id: 'tk_2', commits: 3, files: 2, add: 10, del: 4 },
    ])
    expect(partial.commits).toBe(3)
    expect(partial.commitsMissing).toBe(1)
  })
})
