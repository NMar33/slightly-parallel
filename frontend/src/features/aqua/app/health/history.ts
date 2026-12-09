import { postJson } from '../../../../lib/getJson'
import { persistPref, removePref } from '../../../../lib/uiPrefs'
import { isoDay, MINUTE_MS } from '../../../../utils/dateUtils'
import type { ActId, Break, Day } from './healthModel'

export const HISTORY_URL = '/api/time/health-days'
// The smart timer treats an absence exceeding three hours as long
// (timeauto.RESUME_WITHIN_SEC). A night between two workdays is also away.
const MAX_BREAK_MIN = 3 * 60
export function isDayBreak(b: Break, date: string): boolean {
  return b.len <= MAX_BREAK_MIN && isoDay(new Date(b.at)) === date && isoDay(new Date(b.at + b.len * MINUTE_MS)) === date
}

const SYNC_INTERVAL = 5 * MINUTE_MS
const PENDING_PREFIX = 'sp-term-health-pending:'

export interface HealthDay {
  date: string
  green_min: number
  yellow_min: number
  red_min: number
  longest_min: number
  stretch_min: number
  stretches: number
  breaks_version?: 2
  breaks: number
  break_min: number
  actions: Partial<Record<ActId, number>>
  action_events?: Partial<Record<ActId, string[]>>
}

export function summarize(d: Day): HealthDay {
  const actions: HealthDay['actions'] = {}
  const events: Partial<Record<ActId, string[]>> = {}
  for (const item of d.done) {
    const id = typeof item.id === 'string' && item.id.trim() ? item.id : ''
    if (id) {
      const list = events[item.act] ?? []
      if (list.includes(id)) continue
      list.push(id)
      events[item.act] = list
    }
    actions[item.act] = (actions[item.act] ?? 0) + 1
  }
  const breaks = d.breaks.filter(b => isDayBreak(b, d.date))
  return {
    date: d.date, green_min: Math.round(Math.max(0, d.wk - d.inYellow - d.inRed)),
    yellow_min: Math.round(d.inYellow), red_min: Math.round(d.inRed),
    longest_min: Math.round(d.peak), stretch_min: Math.round(d.stretchMinutes), stretches: d.stretches, breaks_version: 2, breaks: breaks.length,
    break_min: Math.round(breaks.reduce((sum, b) => sum + b.len, 0)), actions,
    ...(Object.keys(events).length ? { action_events: events } : {}),
  }
}

/** One writer per mounted terminal. An unacknowledged final day survives a reload. */
export function historyWriter() {
  let lastAttempt = -Infinity
  let lastSent = ''
  const pending = new Map<string, HealthDay>()
  const inFlight = new Set<string>()
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(PENDING_PREFIX)) continue
      try {
        pending.set(key, JSON.parse(localStorage.getItem(key)!))
      } catch {
        removePref(key)
      }
    }
  } catch { /* Storage is optional. */ }

  function drain() {
    for (const [key, day] of pending) {
      if (inFlight.has(key)) continue
      inFlight.add(key)
      void postJson(HISTORY_URL, day).then(() => {
        pending.delete(key)
        removePref(key)
      }, () => undefined).finally(() => inFlight.delete(key))
    }
  }

  return (d: Day, now: number, force: boolean, final = false) => {
    if (!force && now - lastAttempt < SYNC_INTERVAL) return
    lastAttempt = now
    if (d.wk || d.breaks.length || d.done.length) {
      const day = summarize(d)
      const signature = JSON.stringify(day)
      if (final) {
        // Distinct snapshots from two windows may both need a retry.
        const key = PENDING_PREFIX + signature
        pending.set(key, day)
        persistPref(key, signature)
      } else if (signature !== lastSent) {
        lastSent = signature
        void postJson(HISTORY_URL, day).catch(() => {
          if (lastSent === signature) lastSent = ''
          if (lastAttempt === now) lastAttempt = -Infinity
        })
      }
    }
    if (pending.size) drain()
  }
}
