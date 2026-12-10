import { useId, useRef, useState, type FormEvent } from 'react'
import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/aqua'
import { ApiError, postJson } from '../../lib/getJson'
import { useFormValidation } from '../../hooks/useFormValidation'
import { SportField } from './SportField'
import { sportNumber, validSets } from './sportValidation'
import { FIELD } from '../aqua/app/health/Health'
import { exerciseName, holdTime, sportChanged, sportRequestId, SPORT_URL, type Exercise, type SportDay, type SportEntry } from './sportModel'

export function SportEntryForm({ data, compact = false }: { data: SportDay; compact?: boolean }) {
  const [choice, choose] = useState(data.last_exercise)
  const formId = useId()
  const exercises = data.exercises.filter(ex => !ex.hidden)
  const exercise = exercises.find(ex => ex.id === choice) ?? exercises[0]
  if (!exercise) return <p>{t('Show or add an exercise to record sets.')}</p>
  return <div className={compact
    ? 'flex min-w-0 flex-wrap items-end has-[[aria-invalid=true]]:items-start gap-4 text-11 text-secondary [&_input]:w-48'
    : 'flex flex-wrap items-end has-[[aria-invalid=true]]:items-start gap-6 text-11 text-secondary'}>
    <label className="flex min-w-0 max-w-full flex-col gap-2">{t('Exercise')}
      <select form={formId} className={FIELD} title={exerciseName(exercise)} value={exercise.id} onChange={e => choose(e.target.value)}>
        {exercises.map(ex => <option key={ex.id} value={ex.id}>{exerciseName(ex)}</option>)}
      </select>
    </label>
    <EntryFields key={`${exercise.id}/${exercise.input_kind}/${exercise.weight_kind}`} exercise={exercise} last={data.latest[exercise.id]}
      compact={compact} formId={formId} />
  </div>
}

function EntryFields({ exercise, last, compact, formId }: { exercise: Exercise; last?: SportEntry; compact: boolean; formId: string }) {
  const kind = exercise.input_kind
  const run = kind === 'distance_time'
  const holds = kind === 'duration'
  const weighted = exercise.weight_kind !== 'none'
  const extra = exercise.weight_kind === 'bodyweight'
  const label = run ? t('Minutes') : holds ? t('Holds (m:ss)') : t('Reps')
  const shortLabel = run ? t('min') : holds ? t('m:ss') : t('Reps')
  const [values, setValues] = useState(run ? String(last?.minutes ?? '') : last?.sets.map(n => holds ? holdTime(n) : n).join(', ') ?? '')
  const [km, setKm] = useState(String(run ? last?.sets[0] ?? '' : ''))
  const [weight, setWeight] = useState(String(last?.weight ?? ''))
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const validation = useFormValidation()
  const pending = useRef<{ body: string; id: string } | null>(null)
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (busy) return
    setMessage('')
    validation.clear()
    const form = e.currentTarget
    const load = weighted ? sportNumber(weight) : null
    if (weighted && ((!extra && load === null) || Number.isNaN(load))) {
      return validation.reject(form, 'weight', t('Enter a weight from 0 to 1,000,000 kg.'))
    }
    const durationText = values.trim().replace(',', '.')
    if (run && (!/^\d+(?:\.\d+)?$/.test(durationText) || !(Number(durationText) > 0 && Number(durationText) <= 1_000_000))) {
      return validation.reject(form, 'values', t('Enter minutes greater than 0 and up to 1,000,000.'))
    }
    if (!run && !validSets(values, holds)) {
      return validation.reject(form, 'values', holds ? t('Enter holds as m:ss separated by commas.') : t('Enter positive whole repetitions separated by commas.'))
    }
    const distance = run ? sportNumber(km) : null
    if (run && !(distance !== null && distance > 0)) {
      return validation.reject(form, 'km', t('Enter kilometres greater than 0 and up to 1,000,000.'))
    }
    setBusy(true)
    const body = { exercise: exercise.id, values: run ? durationText : values, km: distance, weight: load }
    const serialized = JSON.stringify(body)
    try {
      if (pending.current?.body !== serialized) {
        pending.current = { body: serialized, id: sportRequestId() }
      }
      await postJson(SPORT_URL + '/entries', { ...body, request_id: pending.current.id })
      pending.current = null
      sportChanged()
      setMessage(t('Sets recorded.'))
    } catch (err) {
      setMessage(err instanceof ApiError && err.status === 422
        ? (run ? t('Enter positive minutes and kilometres.') : holds ? t('Enter holds as m:ss separated by commas.') : t('Enter positive whole repetitions separated by commas.'))
        : t('Could not record sets.'))
    } finally { setBusy(false) }
  }
  return <form className="contents" id={formId} noValidate onSubmit={submit} onChange={() => { validation.clear(); setMessage('') }}>
    {weighted && <SportField label={extra ? t('+ kg') : t('kg')} error={validation.errorFor('weight')}>
      <input aria-label={extra ? t('Optional added weight (kg)') : t('Weight (kg)')} className={`${FIELD} w-64`}
        inputMode="decimal" aria-required={!extra || undefined} {...validation.field('weight')} value={weight} onChange={e => setWeight(e.target.value)} />
    </SportField>}
    <SportField label={compact ? shortLabel : label} error={validation.errorFor('values')}>
      <input aria-label={label} className={FIELD} size={14} aria-required {...validation.field('values')} maxLength={500} value={values} inputMode={run ? 'decimal' : 'text'}
        placeholder={run ? undefined : holds ? t('1:00, 0:45') : t('10, 10, 10')} onChange={e => setValues(e.target.value)} />
    </SportField>
    {run && <SportField label={compact ? t('km') : t('Kilometres')} error={validation.errorFor('km')}>
      <input aria-label={t('Kilometres')} className={`${FIELD} w-64`} inputMode="decimal" aria-required {...validation.field('km')} value={km} onChange={e => setKm(e.target.value)} />
    </SportField>}
    <Button type="submit" size="sm" disabled={busy}>{t('Record')}</Button>
    {message && <span role="status" className="col-span-full basis-full text-11">{message}</span>}
  </form>
}
