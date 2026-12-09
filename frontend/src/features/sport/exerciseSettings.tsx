import { useId, useRef, useState, type FormEvent } from 'react'
import { Button } from '../../components/primitives/Button'
import { Segmented } from '../../components/Segmented'
import { useFormValidation } from '../../hooks/useFormValidation'
import { SportField } from './SportField'
import { sportNumber } from './sportValidation'
import { t } from '../../i18n/scope/aqua'
import { ApiError, postJson } from '../../lib/getJson'
import { FIELD } from '../aqua/app/health/Health'
import { exerciseName, holdTime, pretty, sportChanged, sportRequestId, SPORT_URL, type Exercise, type InputKind, type WeightKind } from './sportModel'

const GROUPS = ['strength', 'static', 'cardio']
export function groupName(group: string) {
  switch (group) {
    case 'strength': return t('Strength')
    case 'static': return t('Static holds')
    case 'cardio': return t('Cardio')
    default: return group
  }
}

export function quantity(kind: InputKind, n: number) {
  if (kind === 'duration') return holdTime(n)
  if (kind === 'distance_time') return t('{n} km', { n: pretty(n) })
  return pretty(n)
}

export function useSportWrite() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function run(action: () => Promise<unknown>, done?: () => void) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await action()
      sportChanged()
      done?.()
    } catch (err) {
      setError(err instanceof ApiError && err.status === 422 ? t('Check the exercise fields and positive goals or rates.') : t('Could not save the sport journal.'))
    } finally { setBusy(false) }
  }
  return { busy, error, run }
}

export function ExerciseEditor({ exercise: ex, used, groups, close }: { exercise?: Exercise; used: boolean; groups: string[]; close: () => void }) {
  const [kind, setKind] = useState<InputKind>(ex?.input_kind ?? 'reps')
  const [weight, setWeight] = useState<WeightKind>(ex?.weight_kind ?? 'bodyweight')
  const [group, setGroup] = useState(ex?.group ?? 'strength')
  const groupList = [...new Set([...GROUPS, ...groups])]
  const custom = useId()
  const write = useSportWrite()
  const validation = useFormValidation()
  const pending = useRef<{ body: string; id: string } | null>(null)
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    const name = String(values.get('name')).trim()
    const form = event.currentTarget
    const groupName = group === custom ? String(values.get('custom')).trim() : group
    const rate = sportNumber(values.get('rate'))
    const goal = sportNumber(values.get('goal'))
    validation.clear()
    if (!name) return validation.reject(form, 'name', t('Enter an exercise name.'))
    if (!groupName) return validation.reject(form, 'custom', t('Enter a group name.'))
    if (rate === null || !(rate > 0)) return validation.reject(form, 'rate', t('Enter a rate greater than 0 and up to 1,000,000.'))
    if (goal !== null && (!(goal > 0) || (kind !== 'distance_time' && !Number.isInteger(goal)))) {
      return validation.reject(form, 'goal', kind === 'distance_time'
        ? t('Enter a goal greater than 0 and up to 1,000,000.') : t('Enter a whole-number goal from 1 to 1,000,000.'))
    }
    const definition: Omit<Exercise, 'id'> = {
      name: ex && name === exerciseName(ex) ? ex.name : name,
      group: groupName,
      input_kind: kind, weight_kind: weight, hidden: values.has('hidden'),
      daily_goal: goal, rate,
    }
    const path = SPORT_URL + '/exercises' + (ex ? '/' + encodeURIComponent(ex.id) : '')
    let payload: Record<string, unknown> = definition
    if (!ex) {
      const serialized = JSON.stringify(definition)
      if (pending.current?.body !== serialized) {
        pending.current = { body: serialized, id: sportRequestId() }
      }
      payload = { ...definition, request_id: pending.current.id }
    }
    void write.run(() => postJson(path, payload), () => { pending.current = null; close() })
  }
  const rateLabel = kind === 'reps' ? t('Units per repetition') : kind === 'duration' ? t('Units per minute') : t('Units per kilometre')
  const goalLabel = kind === 'reps' ? t('Goal (repetitions)') : kind === 'duration' ? t('Goal (seconds)') : t('Goal (km)')
  return <form className="flex flex-wrap gap-8 items-end has-[[aria-invalid=true]]:items-start py-4 text-12" noValidate onSubmit={save} onChange={validation.clear} aria-label={ex ? t('Edit exercise') : t('Add exercise')}>
    <SportField label={t('Exercise name')} error={validation.errorFor('name')}>
      <input className={FIELD} aria-required {...validation.field('name')} maxLength={80} defaultValue={ex ? exerciseName(ex) : ''} />
    </SportField>
    <div className="flex min-w-0 flex-col items-start gap-2">
      <span>{t('Exercise group')}</span>
      <Segmented label={t('Exercise group')} shape="pill" value={group} onChange={v => { setGroup(v); validation.clear() }}
        className="max-w-full flex-wrap" options={[...groupList.map(g => [g, groupName(g)] as const), [custom, t('New group…')]]} />
    </div>
    {group === custom && <SportField label={t('Group name')} error={validation.errorFor('custom')}>
      <input className={FIELD} aria-required {...validation.field('custom')} maxLength={80} />
    </SportField>}
    <fieldset disabled={used} className="min-w-0 disabled:opacity-60">
      <legend>{t('Input type')}</legend>
      <Segmented<InputKind> label={t('Input type')} shape="pill" value={kind} onChange={v => { setKind(v); validation.clear() }}
        className="max-w-full flex-wrap" options={[['reps', t('Reps')], ['duration', t('Holds (m:ss)')], ['distance_time', t('Distance and time')]]} />
    </fieldset>
    <div className="flex min-w-0 flex-col items-start gap-2">
      <span>{t('Weight type')}</span>
      <Segmented<WeightKind> label={t('Weight type')} shape="pill" value={weight} onChange={setWeight}
        className="max-w-full flex-wrap" options={[['none', t('No weight')], ['bodyweight', t('Body weight + optional weight')], ['weight_only', t('External weight only')]]} />
    </div>
    <SportField label={rateLabel} error={validation.errorFor('rate')}>
      <input className={FIELD} inputMode="decimal" aria-required {...validation.field('rate')} defaultValue={ex?.rate ?? 1} />
    </SportField>
    <SportField label={goalLabel} error={validation.errorFor('goal')}>
      <input className={FIELD} inputMode={kind === 'distance_time' ? 'decimal' : 'numeric'} {...validation.field('goal')} defaultValue={ex?.daily_goal ?? ''} />
    </SportField>
    {ex && <label><input type="checkbox" name="hidden" defaultChecked={ex.hidden} /> {t('Hide exercise')}</label>}
    <div className="inline-flex items-center gap-8 whitespace-nowrap">
      <Button type="submit" size="sm" disabled={write.busy}>{t('Save')}</Button>
      <Button size="sm" onClick={close}>{t('Cancel')}</Button>
    </div>
    {!validation.error && write.error && <p role="alert" className="m-0 basis-full text-11">{write.error}</p>}
  </form>
}
