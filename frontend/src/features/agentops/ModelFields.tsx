import { useId } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Input } from '../../components/primitives/Input'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { fetchSettings, SETTINGS_QUERY_KEY } from '../../lib/settings'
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
  return <label className={FIELD_LABEL}>{label}
    <Input aria-label={label} className="font-mono w-full min-w-0" value={value}
      title={options ? label : t('Pick one, or type a model name')} list={id}
      invalid={!!value && !FREE_CHOICE_RE.test(value)} onChange={e => change(e.target.value)} />
    <datalist id={id}>{[...new Set(suggestions)].map(option => <option key={option} value={option} />)}</datalist>
  </label>
}

export function validChoice(choice: ModelChoice) {
  return !(choice.model && choice.tier) && [choice.model, choice.tier, choice.cli].every(v => !v || FREE_CHOICE_RE.test(v))
}

const COMMON_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']
/** What the server takes for each CLI (check_options in backend/agentops/spawn_terminal.py). */
const EFFORTS = new Map([
  ['claude-code', COMMON_EFFORTS], ['codex', [...COMMON_EFFORTS, 'ultra']], ['antigravity', ['none', ...COMMON_EFFORTS]], ['opencode', []],
])
/** Without a CLI the server picks one, so only what each of the three takes is offered. */
const effortsOf = (cli?: string) => cli ? EFFORTS.get(cli) ?? [] : COMMON_EFFORTS

/**
 * The choice without a level its CLI does not take. A CLI is typed letter by letter:
 * only a known one, or none, decides.
 */
export function fitReasoning(choice: ModelChoice, inheritedCli?: string): ModelChoice {
  const cli = choice.cli ?? inheritedCli
  if (!choice.reasoning || (cli && !EFFORTS.has(cli)) || effortsOf(cli).includes(String(choice.reasoning))) return choice
  const { reasoning: _, ...rest } = choice
  return rest
}

/** `inheritedCli` is the CLI of the launch defaults, used while this choice names none. */
export function ModelFields({ value, change, clis, tiers, inheritedCli }: {
  value: ModelChoice; change: (choice: ModelChoice) => void; clis: string[]; tiers?: string[]; inheritedCli?: string
}) {
  const reasoning = String(value.reasoning ?? '')
  const efforts = effortsOf(value.cli ?? inheritedCli)
  function set(key: keyof ModelChoice, next: string) {
    const copy = { ...value }
    if (!next) delete copy[key]
    else {
      copy[key] = next
      if (key === 'tier') delete copy.model
      if (key === 'model') delete copy.tier
    }
    change(key === 'cli' ? fitReasoning(copy, inheritedCli) : copy)
  }
  return <div className={`${FIELD_GRID} items-end`}>
    <FreeChoice label="CLI" options={clis} value={value.cli ?? ''} change={v => set('cli', v)} />
    <FreeChoice label={t('Model')} value={value.model ?? ''} change={v => set('model', v)} />
    {tiers && <FreeChoice label={t('Tier')} options={tiers} value={value.tier ?? ''} change={v => set('tier', v)} />}
    <label className={FIELD_LABEL}>{t('Reasoning')}
      <select className={FIELD} value={reasoning} onChange={e => set('reasoning', e.target.value)}>
        <option value="">{t('CLI default')}</option>
        {/* A saved value the CLI does not take stays visible, so it can be changed. */}
        {[...new Set([...efforts, ...(reasoning ? [reasoning] : [])])].map(level => <option key={level} value={level}>{level}</option>)}
      </select>
    </label>
  </div>
}

export function ModelResult({ parameters }: { parameters?: Values }) {
  if (!parameters?.model_source) return null
  const sources: Record<string, string> = {
    direct: t('Direct choice'), defaults: t('Launch defaults'), individual: t('Individual'),
    role: t('Role'), team: t('Team'), project: t('Project'), cli_default: t('CLI default'), fork: 'Fork',
  }
  const cliSource = parameters.cli_source && parameters.cli_source !== parameters.model_source
    ? 'CLI · ' + (sources[String(parameters.cli_source)] ?? String(parameters.cli_source)) : undefined
  return <span> · {[parameters.cli, cliSource, parameters.model, parameters.tier, parameters.reasoning,
    sources[String(parameters.model_source)] ?? parameters.model_source].filter(v => v != null && v !== '').join(' · ')}</span>
}
