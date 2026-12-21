import { Button } from '../../components/primitives/Button'
import { PillGroup } from '../../components/PillGroup'
import { FIELD, LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { cliOptions, FreeChoice } from './ModelFields'
import type { AgentOption, Values } from './view'

const labels: Record<string, string> = {
  purpose: t('Purpose'), duties: t('Instructions'), boundaries: t('Boundaries'), contacts: t('Contacts'),
  cli: 'CLI', model: t('Model'), tier: t('Tier'), reasoning: t('Reasoning'), engine: t('Engine'),
  actions: t('Suggested permissions'), count: t('Internal reviewers'), enabled: t('Internal review'), start: t('Start instruction'),
}

export function RoleFields({ template, values, change, agent, tiers }: {
  template: Values; values: Values; change: (next: Values) => void; agent?: AgentOption; tiers: string[]
}) {
  const keys = [...new Set([...Object.keys(labels), ...Object.keys(template), ...Object.keys(agent?.effective ?? {}), ...Object.keys(values)])]
  function field(key: string) {
    const label = labels[key] ?? key
    const current = agent?.effective[key]
    const value = Object.hasOwn(values, key) ? values[key] ?? template[key] : agent ? current : template[key]
    const set = (next: unknown) => change({ ...values, [key]: next })
    const text = String(value ?? '')
    const input = () => {
      if (key === 'enabled' || typeof value === 'boolean') return <PillGroup label={label}
        options={[[ 'true', t('On') ], [ 'false', t('Off') ]]} value={text}
        onChange={next => set(next === '' ? null : next === 'true')} />
      if (key === 'count' || typeof value === 'number') return <label className={LABEL}>{label}
        <input className={FIELD} type="number" value={text} min={key === 'count' ? 0 : undefined}
          onChange={e => set(e.target.value === '' ? null : e.target.valueAsNumber)} />
      </label>
      if (['cli', 'model', 'tier'].includes(key)) return <FreeChoice label={label}
        options={key === 'cli' ? cliOptions : key === 'tier' ? tiers : undefined} value={text} change={next => set(next || null)} />
      if (Array.isArray(value) || ['actions', 'duties', 'boundaries'].includes(key)) {
        const lines = key === 'duties' || key === 'boundaries'
        const contents = Array.isArray(value) ? value.join(lines ? '\n' : ', ') : text
        return <label className={LABEL}>{label}
          <textarea className={FIELD + ' w-full'} defaultValue={contents} key={values[key] === null ? 'reset:' + contents : 'draft'}
            onChange={e => {
              const parts = e.target.value.split(lines ? '\n' : ',').map(s => s.trim()).filter(Boolean)
              set(parts.length ? parts : null)
            }} />
        </label>
      }
      if (typeof value === 'object' && value !== null) return <div>{label} · <code>{JSON.stringify(value)}</code></div>
      return <label className={LABEL}>{label}
        <input className={FIELD + ' w-full'} value={text} onChange={e => set(e.target.value || null)} />
      </label>
    }
    return <div className="flex flex-col gap-4" key={key}>
      {input()}
      {agent && <div className="flex items-center flex-wrap gap-4 text-12 text-secondary">
        {!!agent.sources[key] && <span>{agent.sources[key] === 'agent' ? t('Individual') : t('Template')} · {JSON.stringify(current)}</span>}
        {(Object.hasOwn(values, key) || agent.sources[key] === 'agent') &&
          <Button size="sm" disabled={values[key] === null} onClick={() => set(null)}>{t('Restore default')}</Button>}
      </div>}
    </div>
  }
  return <div className="grid grid-cols-1 md:grid-cols-2 gap-12">{keys.map(field)}</div>
}
