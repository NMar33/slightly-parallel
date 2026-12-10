import { DAY_MS, MINUTE_MS, pad2 } from '../utils/dateUtils'
import { monthOf, monthShort, weekdayLong } from './months'

/**
 * The time of day in a time zone, for the title row's clock: the wall
 * clock in an IANA zone (the system's when none is given), how far it is
 * from here, and the zones the browser knows. Intl.DateTimeFormat reads the
 * wall clock; the words (months, weekdays) come from months.ts, in the
 * interface language: «6 дек» / «6 Dec», «понедельник, 7 декабря 2026».
 */

const zoneOption = (timeZone?: string) => (timeZone ? { timeZone } : {})

/** Is `zone` an IANA zone this browser knows? */
export function isZone(zone: unknown): zone is string {
  if (typeof zone !== 'string' || !zone) return false
  try { new Intl.DateTimeFormat('en', { timeZone: zone }); return true } catch { return false }
}

/** Every IANA zone the browser knows; empty where Intl cannot list them. */
export function allZones(): string[] {
  const list = (Intl as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf
  try { return typeof list === 'function' ? list('timeZone') : [] } catch { return [] }
}

/** «New York» from «America/New_York». */
export const zoneLabel = (zone: string) => (zone.split('/').pop() ?? zone).replace(/_/g, ' ')

interface Wall { year: number; month: number; day: number; hour: number; minute: number; second: number }

/** The wall clock in `timeZone` at `nowMs`; `month` is 0–11. */
function wall(nowMs: number, timeZone?: string): Wall {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric', hourCycle: 'h23',
    ...zoneOption(timeZone),
  }).formatToParts(nowMs).map((p) => [p.type, Number(p.value)]))
  return { year: parts.year!, month: parts.month! - 1, day: parts.day!, hour: parts.hour!, minute: parts.minute!, second: parts.second! }
}

/** The wall clock read as if it were UTC, in ms: two zones' readings subtract to their distance. */
const wallMs = (w: Wall) => Date.UTC(w.year, w.month, w.day, w.hour, w.minute)

/** «09:05» — 24 h. */
export function hoursMinutes(nowMs: number, timeZone?: string): string {
  const w = wall(nowMs, timeZone)
  return `${pad2(w.hour)}:${pad2(w.minute)}`
}

/** «09:05:42» — 24 h, with seconds. */
export function hoursMinutesSeconds(nowMs: number, timeZone?: string): string {
  return `${hoursMinutes(nowMs, timeZone)}:${pad2(wall(nowMs, timeZone).second)}`
}

/** «6 Dec» · «6 дек». */
export function dayMonthIn(nowMs: number, timeZone?: string): string {
  const w = wall(nowMs, timeZone)
  return `${w.day} ${monthShort(w.month)}`
}

/** «Monday, 7 December 2026» · «понедельник, 7 декабря 2026». */
export function fullDate(nowMs: number, timeZone?: string): string {
  const w = wall(nowMs, timeZone)
  // getUTCDay counts from Sunday; months.ts from Monday.
  const weekday = (new Date(Date.UTC(w.year, w.month, w.day)).getUTCDay() + 6) % 7
  return `${weekdayLong(weekday)}, ${w.day} ${monthOf(w.month)} ${w.year}`
}

/** How far `zone` is from `here` at `nowMs`: minutes ahead (negative: behind), and calendar days ahead. */
export function zoneDistance(nowMs: number, zone: string, here?: string): { minutes: number; days: number } {
  const there = wallMs(wall(nowMs, zone))
  const local = wallMs(wall(nowMs, here))
  return { minutes: Math.round((there - local) / MINUTE_MS), days: Math.floor(there / DAY_MS) - Math.floor(local / DAY_MS) }
}

/** «+6» · «−8» · «+5:30» · «±0»: a distance in hours, for «{n} h». */
export function hoursApart(minutes: number): string {
  const abs = Math.abs(minutes)
  const sign = minutes > 0 ? '+' : minutes < 0 ? '−' : '±'
  return `${sign}${Math.floor(abs / 60)}${abs % 60 ? `:${pad2(abs % 60)}` : ''}`
}

/** Zones offered before anything is typed: a few that people work across. */
export const COMMON_ZONES = [
  'Europe/London', 'Europe/Berlin', 'Europe/Moscow', 'Asia/Dubai', 'Asia/Kolkata', 'Asia/Singapore', 'Asia/Tokyo',
  'Australia/Sydney', 'America/New_York', 'America/Chicago', 'America/Los_Angeles', 'America/Sao_Paulo',
] as const

/** «UTC+9:00» · «UTC−3:00» · «UTC+5:30»: a zone's offset from UTC at `nowMs`. */
export function utcOffset(nowMs: number, zone: string): string {
  const { minutes } = zoneDistance(nowMs, zone, 'UTC')
  const abs = Math.abs(minutes)
  return `UTC${minutes < 0 ? '−' : '+'}${Math.floor(abs / 60)}:${pad2(abs % 60)}`
}
