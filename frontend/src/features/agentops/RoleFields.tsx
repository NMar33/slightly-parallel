import { Button } from '../../components/primitives/Button'
import { PillGroup } from '../../components/PillGroup'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { FreeChoice } from './ModelFields'
import type { AgentOption, Values } from './view'

export const ROLE_LABELS: Record<string, string> = {
  purpose: t('Purpose'), duties: t('Instructions'), added_duties: t('Personal instructions'), boundaries: t('Boundaries'), contacts: t('Contacts'),
  cli: 'CLI', model: t('Model'), tier: t('Tier'), reasoning: t('Reasoning'), engine: t('Engine'),
  actions: t('Suggested permissions'), count: t('Internal reviewers'), enabled: t('Internal review'), start: t('Start instruction'),
}

/** A role field by name. Only some templates carry an origin, so the form does not offer it by itself. */
export const roleLabel = (key: string) => ROLE_LABELS[key] ?? (key === 'origin' ? t('Origin') : key)

/** Instructions as they are typed, one to a line. */
export const linesOf = (text: string) => text.split('\n').map(line => line.trim()).filter(Boolean)

/** A value of a role in words: a list without brackets, a switch as On or Off. */
export function plain(value: unknown): string {
  if (Array.isArray(value)) return value.map(plain).join(', ') || '—'
  if (typeof value === 'boolean') return value ? t('On') : t('Off')
  return value && typeof value === 'object' ? JSON.stringify(value) : String(value ?? '—')
}

export function RoleFields({ template, values, change, agent, clis, tiers }: {
  template: Values; values: Values; change: (next: Values) => void; agent?: AgentOption; clis: string[]; tiers: string[]
}) {
  const keys = [...new Set([...Object.keys(ROLE_LABELS), ...Object.keys(template), ...Object.keys(agent?.effective ?? {}), ...Object.keys(values)])]
  function field(key: string) {
    const label = roleLabel(key)
    const current = agent?.effective[key]
    const value = Object.hasOwn(values, key) ? values[key] ?? template[key] : agent ? current : template[key]
    const set = (next: unknown) => change({ ...values, [key]: next })
    const text = String(value ?? '')
    const input = () => {
      if (key === 'enabled' || typeof value === 'boolean') return <PillGroup label={label}
        options={[[ 'true', t('On') ], [ 'false', t('Off') ]]} value={text}
        onChange={next => set(next === '' ? null : next === 'true')} />
      if (key === 'count' || typeof value === 'number') return <label className={FIELD_LABEL}>{label}
        <input className={FIELD} type="number" value={text} min={key === 'count' ? 0 : undefined}
          onChange={e => set(e.target.value === '' ? null : e.target.valueAsNumber)} />
      </label>
      if (['cli', 'model', 'tier'].includes(key)) return <FreeChoice label={label}
        options={key === 'cli' ? clis : key === 'tier' ? tiers : undefined} value={text} change={next => set(next || null)} />
      if (Array.isArray(value) || ['actions', 'duties', 'added_duties', 'boundaries'].includes(key)) {
        const lines = key !== 'actions'
        const contents = Array.isArray(value) ? value.join(lines ? '\n' : ', ') : text
        return <label className={FIELD_LABEL}>{label}
          <textarea className={FIELD} defaultValue={contents} key={values[key] === null ? 'reset:' + contents : 'draft'}
            onChange={e => {
              const parts = lines ? linesOf(e.target.value) : e.target.value.split(',').map(s => s.trim()).filter(Boolean)
              set(parts.length ? parts : null)
            }} />
        </label>
      }
      if (typeof value === 'object' && value !== null) return <div>{label} · <code>{JSON.stringify(value)}</code></div>
      return <label className={FIELD_LABEL}>{label}
        <input className={FIELD} value={text} onChange={e => set(e.target.value || null)} />
      </label>
    }
    return <div className="flex flex-col gap-4" key={key}>
      {input()}
      {agent && <div className="flex items-center flex-wrap gap-4 text-12 text-secondary">
        {!!agent.sources[key] && <span>{agent.sources[key] === 'agent' ? t('Individual') : t('Template')} · {plain(current)}</span>}
        {(Object.hasOwn(values, key) || agent.sources[key] === 'agent') &&
          <Button size="sm" disabled={values[key] === null} onClick={() => set(null)}>{t('Restore default')}</Button>}
      </div>}
    </div>
  }
  return <div className="grid grid-cols-1 md:grid-cols-2 gap-12">{keys.map(field)}</div>
}
