import { useEffect, useState } from 'react'
import { t } from '../../i18n/scope/aqua'
import { getJson } from '../../lib/getJson'

export type InputKind = 'reps' | 'duration' | 'distance_time'
export type WeightKind = 'bodyweight' | 'weight_only' | 'none'
export interface Exercise {
  id: string; name: string; group: string; input_kind: InputKind; weight_kind: WeightKind
  rate: number; daily_goal: number | null; hidden: boolean
}
export interface SportEntry {
  id: string; exercise: string; at: string; sets: number[]; minutes: number | null; weight: number | null
  weight_kind: WeightKind; body_weight: number | null; units: number
}
export interface SportDay {
  day: string; settings: { body_weight: number | null; daily_goal: number | null }
  exercises: Exercise[]; entries: SportEntry[]; last_exercise: string | null
  latest: Partial<Record<string, SportEntry>>
  stats: Record<string, { today: number; week: number; best_day: number; best_set: number
    volume_today: number | null; volume_week: number | null; best_load: { kg: number; reps: number } | null }>
  units_by_day: Record<string, number>
  units_history: Record<string, number>
  progress?: Record<string, ExerciseProgress>
}

export type ProgressMeasure = 'reps' | 'duration' | 'distance_time' | 'total_1rm' | 'added_1rm' | 'external_1rm'
export interface ExerciseProgress {
  measure: ProgressMeasure
  weeks: { start: string; value: number | null; volume: number | null; pace: number | null }[]
  days: { day: string; best: number; record: boolean }[]
  best: number | null; month_best: number | null; last_record: string | null; streak: number; change_pct: number | null
}

export const SPORT_URL = '/api/time/sport'
const CHANGED = 'sp:sport-changed'

export function useSport(active = true, progress = false) {
  const [data, setData] = useState<SportDay>()
  const [isError, setError] = useState(false)
  useEffect(() => {
    if (!active) return
    let pending: AbortController
    function refresh() {
      pending?.abort()
      const request = new AbortController()
      pending = request
      void getJson<SportDay>(SPORT_URL + (progress ? '?progress=true' : ''), request.signal).then(day => {
        if (!request.signal.aborted) { setData(day); setError(false) }
      }, () => { if (!request.signal.aborted) setError(true) })
    }
    refresh()
    window.addEventListener('focus', refresh)
    window.addEventListener(CHANGED, refresh)
    return () => { pending.abort(); window.removeEventListener('focus', refresh); window.removeEventListener(CHANGED, refresh) }
  }, [active, progress])
  return { data, isError }
}

export function sportChanged() { window.dispatchEvent(new Event(CHANGED)) }
export const sportRequestId = () => Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('')
export const pretty = (value: number) => String(Number(value.toFixed(2)))
export const holdTime = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`

export function exerciseName(ex: Exercise) {
  // Custom names (including renamed defaults) are displayed as entered.
  switch (ex.name) {
    case 'Push-ups': return t('Push-ups')
    case 'Squats': return t('Squats')
    case 'Pull-ups': return t('Pull-ups')
    case 'Plank': return t('Plank')
    case 'Treadmill run': return t('Treadmill run')
    default: return ex.name
  }
}

export function unitsToday(data: SportDay) {
  return pretty(data.units_by_day[data.day] ?? 0)
}
