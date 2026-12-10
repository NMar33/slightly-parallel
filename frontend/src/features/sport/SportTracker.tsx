import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Pencil } from 'lucide-react'
import { Button } from '../../components/primitives/Button'
import { IconButton } from '../../components/primitives/IconButton'
import { LABEL, TH } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useFormValidation } from '../../hooks/useFormValidation'
import { SportField } from './SportField'
import { sportNumber } from './sportValidation'
import { postJson } from '../../lib/getJson'
import { FIELD } from '../aqua/app/health/Health'
import { SportEntryForm } from './SportEntryForm'
import { ExerciseProgressChart, ProgressCell } from './ExerciseProgressChart'
import { ExerciseEditor, groupName, quantity, useSportWrite } from './exerciseSettings'
import {
  exerciseName, holdTime, pretty, SPORT_URL, unitsToday, useSport,
  type Exercise, type SportDay, type SportEntry,
} from './sportModel'

export interface SportHistory { units: Record<string, number>; goal: number | null }

export function SportTracker({ onWeekUnits, onHistory }: {
  onWeekUnits?: (units: number | null) => void
  onHistory?: (data: SportHistory | null) => void
} = {}) {
  const { data, isError } = useSport(true, true)
  const week = data && !isError ? Object.values(data.units_by_day).reduce((a, b) => a + b, 0) : null
  useEffect(() => { onWeekUnits?.(week) }, [onWeekUnits, week])
  useEffect(() => {
    onHistory?.(data?.units_history && !isError ? { units: data.units_history, goal: data.settings.daily_goal } : null)
  }, [data, isError, onHistory])
  return <section className="min-w-0 flex flex-col gap-12" aria-label={t('Sport tracker')}>
    <div className="flex flex-wrap items-baseline gap-8">
      <h2 className="text-14 font-semibold text-primary">{t('Sport tracker')}</h2>
      {data && <span className="text-11 font-mono text-tertiary">{t('{n} activity units', { n: unitsToday(data) })}</span>}
      {data && data.settings.daily_goal !== null && <>
        <span className="text-11 font-mono text-tertiary">{t('Daily goal: {n}', { n: data.settings.daily_goal })}</span>
        <progress value={data.units_by_day[data.day] ?? 0} max={data.settings.daily_goal} aria-label={t('Daily activity goal')} />
      </>}
    </div>
    {isError && <span role="alert">{t('Could not load exercises.')}</span>}
    {data ? <TrackerBody data={data} /> : !isError && <span role="status">{t('Loading…')}</span>}
  </section>
}

function TrackerBody({ data }: { data: SportDay }) {
  const [editing, setEditing] = useState<string | null>(null)
  const [showHidden, setShowHidden] = useState(false)
  const [opened, setOpened] = useState<string | null>(null)
  const chartId = useId()
  const trigger = useRef<HTMLButtonElement | null>(null)
  useEffect(() => {
    if (!opened) return
    const close = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { setOpened(null); trigger.current?.focus() }
    }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [opened])
  const goals = data.settings
  const groups = new Map<string, Exercise[]>()
  for (const ex of data.exercises.filter(e => !e.hidden || showHidden)) {
    if (!groups.has(ex.group)) groups.set(ex.group, [])
    groups.get(ex.group)!.push(ex)
  }
  const exercise = data.exercises.find(ex => ex.id === editing)
  const selected = data.exercises.find(ex => ex.id === opened && (!ex.hidden || showHidden))
  const progress = selected && data.progress?.[selected.id]
  const showLoads = data.exercises.some(ex => (!ex.hidden || showHidden) && data.stats[ex.id]?.best_load)
  return <>
    <SportEntryForm data={data} />
    <details className="group">
      <summary className="cursor-pointer select-none list-none inline-flex items-center gap-6 text-12 text-brand hover:underline">
        <span className="text-10 transition-transform group-open:rotate-90" aria-hidden>▶</span>{t('Sport settings')}
      </summary>
      <SettingsForm key={`${goals.body_weight}/${goals.daily_goal}`} settings={goals} />
    </details>
    <div className="flex flex-wrap items-center gap-8">
      <Button size="sm" onClick={() => setEditing('new')}>{t('Add exercise')}</Button>
      {data.exercises.some(ex => ex.hidden) && <label className="text-12">
        <input type="checkbox" checked={showHidden} onChange={e => setShowHidden(e.target.checked)} /> {t('Show hidden exercises')}
      </label>}
    </div>
    {editing && <ExerciseEditor key={editing} exercise={exercise} used={Boolean(exercise && data.latest[exercise.id])}
      groups={Array.from(new Set(data.exercises.map(ex => ex.group)))} close={() => setEditing(null)} />}
    <div className="overflow-x-auto">
      <table className="w-full text-12 font-mono">
        <thead className="whitespace-nowrap"><tr className={TH}>
          <th className="text-left">{t('Exercise')}</th>
          <th className="text-right px-8">{t('Progress')}</th>
          {[t('Today'), t('7 days'), t('Best set'), t('Best day'), t('Daily goal')].map(label => <th key={label} className="text-right px-8">{label}</th>)}
          {showLoads && [t('Volume today (kg)'), t('Volume in 7 days (kg)'), t('Heaviest set')].map(label =>
            <th key={label} className="text-right px-8" title={t('Only sets with a known total weight')}>{label}</th>)}
          <th><span className="sr-only">{t('Edit exercise')}</span></th>
        </tr></thead>
        {Array.from(groups, ([group, exercises]) => <tbody key={group}>
          <tr className="bg-elevated/50"><th scope="rowgroup" colSpan={showLoads ? 11 : 8} className={`${LABEL} text-left px-8 py-3 font-normal`}>{groupName(group)}</th></tr>
          {exercises.map(ex => {
            const stats = data.stats[ex.id]!
            return <tr key={ex.id} className="cursor-pointer hover:bg-hover" onClick={event => {
              trigger.current = event.currentTarget.querySelector('button[aria-expanded]')
              trigger.current?.focus()
              setOpened(id => id === ex.id ? null : ex.id)
            }}>
              <th scope="row" className="text-left px-8 py-4 font-normal"><button type="button" aria-expanded={opened === ex.id}
                aria-controls={opened === ex.id ? chartId : undefined} aria-label={t('Progress for {name}', { name: exerciseName(ex) })}
                className="font-sans text-secondary whitespace-nowrap text-left hover:underline">{exerciseName(ex)}</button> {ex.hidden && <span className="text-tertiary">{t('(hidden)')}</span>}</th>
              <td className="px-8 text-right"><ProgressCell progress={data.progress?.[ex.id]} /></td>
              {[stats.today, stats.week, stats.best_set, stats.best_day, ex.daily_goal].map((n, i) =>
                <td key={i} className="text-right px-8 tabular">{n === null ? '—' : quantity(ex.input_kind, n)}</td>)}
              {showLoads && <>
                {[stats.volume_today, stats.volume_week].map((n, i) => <td key={i} className="text-right px-8 tabular">{n == null ? '—' : pretty(n)}</td>)}
                <td className="text-right px-8 tabular whitespace-nowrap">{stats.best_load
                  ? t('{kg} kg × {reps}', { kg: pretty(stats.best_load.kg), reps: stats.best_load.reps }) : '—'}</td>
              </>}
              <td className="text-right"><IconButton size={20} label={t('Edit {name}', { name: exerciseName(ex) })}
                onClick={event => { event.stopPropagation(); setEditing(ex.id) }}><Pencil size={12} aria-hidden /></IconButton></td>
            </tr>
          })}
        </tbody>)}
      </table>
    </div>
    {selected && progress && <ExerciseProgressChart key={selected.id} id={chartId} exercise={selected} progress={progress} day={data.day} />}
    {data.entries.length > 0 && <TodayEntries data={data} />}
  </>
}


function SettingsForm({ settings }: { settings: SportDay['settings'] }) {
  const write = useSportWrite()
  const validation = useFormValidation()
  const [saved, setSaved] = useState(false)
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = new FormData(e.currentTarget)
    const fields = { body_weight: sportNumber(form.get('weight')), daily_goal: sportNumber(form.get('goal')) }
    validation.clear()
    if (fields.body_weight !== null && !(fields.body_weight > 0)) {
      return validation.reject(e.currentTarget, 'weight', t('Enter a body weight greater than 0 and up to 1,000,000 kg.'))
    }
    if (fields.daily_goal !== null && !(fields.daily_goal > 0)) {
      return validation.reject(e.currentTarget, 'goal', t('Enter a goal greater than 0 and up to 1,000,000.'))
    }
    void write.run(() => postJson(SPORT_URL + '/settings', fields), () => setSaved(true))
  }
  return <form className="flex flex-wrap items-end has-[[aria-invalid=true]]:items-start gap-8 py-4 text-12" noValidate onSubmit={save} onChange={() => { validation.clear(); setSaved(false) }}>
    <SportField label={t('Body weight (kg)')} error={validation.errorFor('weight')}>
      <input className={FIELD} inputMode="decimal" {...validation.field('weight')} defaultValue={settings.body_weight ?? ''} />
    </SportField>
    <SportField label={t('Daily activity goal')} error={validation.errorFor('goal')}>
      <input className={FIELD} inputMode="decimal" {...validation.field('goal')} defaultValue={settings.daily_goal ?? ''} />
    </SportField>
    <Button size="sm" type="submit" disabled={write.busy}>{t('Save')}</Button>
    {!validation.error && write.error && <p role="alert" className="m-0 basis-full text-11">{write.error}</p>}
    {saved && <span role="status">{t('Saved')}</span>}
  </form>
}

function setWeight(entry: SportEntry) {
  const own = entry.body_weight === null ? t('BW') : t('BW ({n} kg)', { n: entry.body_weight })
  switch (entry.weight_kind) {
    case 'bodyweight': return entry.weight ? t('{own} + {n} kg', { own, n: entry.weight }) : own
    case 'weight_only': return t('{n} kg', { n: entry.weight ?? 0 })
    case 'none': return ''
  }
}

function TodayEntries({ data }: { data: SportDay }) {
  const write = useSportWrite()
  async function remove(id: string) {
    const response = await fetch(`${SPORT_URL}/entries/${encodeURIComponent(id)}`, { method: 'DELETE' })
    if (!response.ok) throw new Error()
  }
  const byId = new Map(data.exercises.map(ex => [ex.id, ex]))
  return <section aria-label={t('Today’s sets')} className="flex flex-col gap-4">
    <h3 className="text-12 font-semibold">{t('Today’s sets')}</h3>
    {data.entries.map(entry => {
      const ex = byId.get(entry.exercise)!
      const values = ex.input_kind === 'distance_time'
        ? t('{n} km in {m} min', { n: pretty(entry.sets[0]!), m: entry.minutes ?? 0 })
        : entry.sets.map(n => ex.input_kind === 'duration' ? holdTime(n) : n).join(', ')
      return <div key={entry.id} className="flex flex-wrap gap-8 items-baseline text-12">
        <time dateTime={entry.at} className="font-mono text-tertiary">{entry.at.slice(11, 16)}</time>
        <span className="font-sans text-secondary whitespace-nowrap">{exerciseName(ex)}</span><span>{values}</span><span>{setWeight(entry)}</span>
        <Button size="bare" variant="danger-text" disabled={write.busy} aria-label={t('Delete {name} at {time}', { name: exerciseName(ex), time: entry.at.slice(11, 16) })}
          onClick={() => void write.run(() => remove(entry.id))}>{t('Delete')}</Button>
      </div>
    })}
    {write.error && <span role="alert">{write.error}</span>}
  </section>
}
