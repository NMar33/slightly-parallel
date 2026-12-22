import { useId } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Input } from '../../components/primitives/Input'
import { FIELD, LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { fetchSettings, SETTINGS_QUERY_KEY } from '../../lib/settings'
import { AGENT_TOOLS } from '../../utils/agentLabel'
import { FREE_CHOICE_RE } from '../settings/autosave'
import type { ModelChoice, Values } from './view'

export function FreeChoice({ label, value, options, change }: {
  label: string; value: string; options?: string[]; change: (value: string) => void
}) {
  const id = useId()
  const settings = useQuery({ queryKey: SETTINGS_QUERY_KEY, queryFn: ({ signal }) => fetchSettings(signal),
    staleTime: 30_000, enabled: !options })
  const suggestions = options ?? settings.data?.groups.flatMap(g =>
    g.settings.flatMap(s => s.free ? s.options : [])) ?? []
  return <label className={LABEL}>{label}
    <Input aria-label={label} className="font-mono w-full min-w-0" value={value}
      title={options ? label : t('Pick one, or type a model name')} list={id}
      invalid={!!value && !FREE_CHOICE_RE.test(value)} onChange={e => change(e.target.value)} />
    <datalist id={id}>{[...new Set(suggestions)].map(option => <option key={option} value={option} />)}</datalist>
  </label>
}

export const cliOptions = AGENT_TOOLS.map(tool => tool.terminalKind)

export function validChoice(choice: ModelChoice) {
  return !(choice.model && choice.tier) && [choice.model, choice.tier, choice.cli].every(v => !v || FREE_CHOICE_RE.test(v))
}

export function ModelFields({ value, change, tiers, className }: {
  value: ModelChoice; change: (choice: ModelChoice) => void; tiers?: string[]; className?: string
}) {
  function set(key: keyof ModelChoice, next: string) {
    const copy = { ...value }
    if (!next) delete copy[key]
    else {
      copy[key] = next
      if (key === 'tier') delete copy.model
      if (key === 'model') delete copy.tier
    }
    change(copy)
  }
  return <div className={className ?? 'flex flex-wrap gap-8 items-end'}>
    <FreeChoice label="CLI" options={cliOptions} value={value.cli ?? ''} change={v => set('cli', v)} />
    <FreeChoice label={t('Model')} value={value.model ?? ''} change={v => set('model', v)} />
    {tiers && <FreeChoice label={t('Tier')} options={tiers} value={value.tier ?? ''} change={v => set('tier', v)} />}
    <label className={LABEL}>{t('Reasoning')}
      <input className={FIELD} value={String(value.reasoning ?? '')} onChange={e => set('reasoning', e.target.value)} />
    </label>
  </div>
}

export function ModelResult({ parameters }: { parameters?: Values }) {
  if (!parameters?.model_source) return null
  const sources: Record<string, string> = {
    direct: t('Direct choice'), defaults: t('Launch defaults'), individual: t('Individual'),
    role: t('Role'), team: t('Team'), project: t('Project'), cli_default: t('CLI default'),
  }
  const cliSource = parameters.cli_source && parameters.cli_source !== parameters.model_source
    ? 'CLI · ' + (sources[String(parameters.cli_source)] ?? String(parameters.cli_source)) : undefined
  return <span> · {[parameters.cli, cliSource, parameters.model, parameters.tier, parameters.reasoning,
    sources[String(parameters.model_source)] ?? parameters.model_source].filter(v => v != null && v !== '').join(' · ')}</span>
}
