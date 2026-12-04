/**
 * The activity index of the «Agents» page (tk_9eaeace2), v1: «which chat
 * will I most likely need today». Pure; tested in pages.test.tsx..
 *
 * Its input is the moments of the operator's turns in each chat over the
 * last two weeks (GET /api/terminal/project-agents, epoch seconds). Five
 * rules, each worth a fixed number of points, each with the words the row's
 * tooltip shows:
 *
 * 1. Active at the last stop (+10, «active at the last stop»). The project's
 *    last «end of work» is the end of the last stretch before the most recent
 *    silence of LONG_GAP_H hours or more, across every chat of the project
 *    (now counts as a turn: hours of silence up to now are such a gap, and
 *    then the last stop is the last turn). A chat with a turn in the
 *    STOP_WINDOW_H hours before that point was in the work when it stopped:
 *    «written to yesterday just before stopping».
 * 2. A daily streak (+2 per day, at most 7 days, «7-day streak»): days in a
 *    row with at least one turn, counted back from today, or from yesterday
 *    when today has none yet. One message a day for a week is active.
 * 3. Days of the last week (+1 per day with a turn, today included,
 *    «4 of the last 7 days»).
 * 4. A busy day lately (+5, «busy 2 days ago»): a day 1–6 days back with
 *    BUSY_TURNS turns or more; the busiest such day names the reason.
 * 5. Today (+3, «today: 5 turns»): any turn since midnight.
 *
 * The score is the sum; ties go to the chat active most recently. Reasons
 * are listed strongest first; a chat with none is «quiet this week».
 */

import { t, tn } from '../../../../i18n/scope/aqua'

/** A silence this long across the whole project is a stop of work. */
export const LONG_GAP_H = 6
/** Turns this close before the stop count as «at the stop». */
export const STOP_WINDOW_H = 2
/** A day with this many turns is a busy one. */
export const BUSY_TURNS = 15
export const POINTS = { stop: 10, streakDay: 2, streakMax: 7, weekDay: 1, busy: 5, today: 3 } as const

const H = 3600

/** The project's last «end of work»: epoch seconds, or null with no such silence. */
export function lastStop(all: number[], now: number): number | null {
  const pts = [...all].filter((x) => x <= now).sort((a, b) => a - b)
  for (let i = pts.length - 1; i >= 0; i--) {
    const next = i === pts.length - 1 ? now : pts[i + 1]!
    if (next - pts[i]! >= LONG_GAP_H * H) return pts[i]!
  }
  return null
}

/** The local calendar day of `at` (epoch seconds) as a day number. Exact across DST: the local date read as a UTC date. */
export function dayOf(at: number): number {
  const d = new Date(at * 1000)
  return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86_400_000
}

export interface Activity {
  score: number
  /** The rules that gave points, strongest first, in words. */
  reasons: string[]
  /** What the rules saw, for tests and the tooltip. */
  facts: { atStop: boolean; streak: number; weekDays: number; busyDaysAgo: number | null; today: number }
}

export function activity(times: number[], stop: number | null, now: number): Activity {
  const today = dayOf(now)
  const perDay = new Map<number, number>()
  for (const at of times) {
    if (at > now) continue
    const d = today - dayOf(at)
    perDay.set(d, (perDay.get(d) ?? 0) + 1)
  }
  const atStop = stop !== null && times.some((at) => at <= stop && at >= stop - STOP_WINDOW_H * H)
  let streak = 0
  for (let d = perDay.has(0) ? 0 : 1; perDay.has(d); d++) streak++
  let weekDays = 0
  for (let d = 0; d < 7; d++) if (perDay.has(d)) weekDays++
  let busyDaysAgo: number | null = null
  for (let d = 1; d < 7; d++) {
    const n = perDay.get(d) ?? 0
    if (n >= BUSY_TURNS && (busyDaysAgo === null || n > (perDay.get(busyDaysAgo) ?? 0))) busyDaysAgo = d
  }
  const todayN = perDay.get(0) ?? 0

  const parts: Array<[number, string]> = []
  if (atStop) parts.push([POINTS.stop, t('active at the last stop')])
  if (streak >= 2) parts.push([POINTS.streakDay * Math.min(streak, POINTS.streakMax), t('{n}-day streak', { n: streak })])
  else if (streak === 1) parts.push([POINTS.streakDay, ''])
  if (busyDaysAgo !== null) parts.push([POINTS.busy, busyDaysAgo === 1 ? t('busy yesterday') : t('busy {n} days ago', { n: busyDaysAgo })])
  if (todayN) parts.push([POINTS.today, tn(todayN, 'today: {n} turn', 'today: {n} turns')])
  if (weekDays) parts.push([POINTS.weekDay * weekDays, t('{n} of the last 7 days', { n: weekDays })])
  const score = parts.reduce((s, [p]) => s + p, 0)
  const reasons = parts.filter(([, w]) => w).sort((a, b) => b[0] - a[0]).map(([, w]) => w)
  return { score, reasons: reasons.length ? reasons : [t('quiet this week')], facts: { atStop, streak, weekDays, busyDaysAgo, today: todayN } }
}
