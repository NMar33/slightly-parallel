import { useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { FIELD, LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { FREE_CHOICE_RE } from '../settings/autosave'
import { useReview } from './commands'
import { ReviewModal } from './GraphReview'
import { FreeChoice, ModelFields, validChoice } from './ModelFields'
import type { ProjectView, TeamView } from './view'

export type SettingTarget = 'registry' | 'project' | 'team' | 'tier'

export function SettingsEditor({ view, target, team, close }: {
  view: ProjectView; target: SettingTarget; team?: TeamView; close: () => void
}) {
  const [base] = useState(view.settings)
  const [version] = useState(team?.version)
  const [enabled, setEnabled] = useState(!!base.registry)
  const [create, setCreate] = useState(base.create_roots?.join('\n') ?? '')
  const [scan, setScan] = useState(base.scan_roots?.join('\n') ?? '')
  const [ref, setRef] = useState(base.base ?? '')
  const roots = (text: string) => text.split('\n').map(s => s.trim()).filter(Boolean)
  const [tier, setTier] = useState('')
  const tiers = Object.keys(base.tiers ?? {})
  const [value, change] = useState((target === 'team' ? team?.defaults : target === 'tier' ? {} : base.model_defaults) ?? {})
  const state = useReview(view.project, close)
  const { review } = state
  const permission = target === 'team' && team ? view.permission(team.id, 'ops_graph') : view.permission('project', 'ops_config')
  const valid = target === 'registry' || (validChoice(value) &&
    (target !== 'tier' || (!!value.model && !!value.cli && FREE_CHOICE_RE.test(tier))))
  function prepare() {
    if (!permission.allowed || !valid) return
    if (target === 'team') {
      if (team) review({ op: 'ops_graph', body: { expected_version: version, team_id: team.id, model_defaults: value } })
      return
    }
    const settings = target === 'registry'
      ? { registry: enabled, create_roots: roots(create), scan_roots: roots(scan), base: ref.trim() || null }
      : target === 'tier' ? { tiers: { ...base.tiers, [tier]: value } } : { model_defaults: value }
    review({ op: 'ops_config', body: { settings, expected_version: base.version } })
  }
  const label = target === 'registry' ? 'Registry' : target === 'tier' ? t('Tiers') : t('Default model')
  function pick(name: string) {
    setTier(name)
    change(base.tiers?.[name] ?? {})
  }
  return <ReviewModal label={label} state={state} view={view} close={close} team={target === 'team' ? team : undefined} heading={<>
    <h2>{label} · {target === 'team' ? team?.name : view.project}</h2>
  </>}>
    {target === 'registry' ? <>
      <Switch label="Registry" on={enabled} onChange={setEnabled} />
      <label className={LABEL}>{t('Creation roots')}<textarea className={FIELD + ' w-full'} value={create}
        onChange={e => setCreate(e.target.value)} /></label>
      <label className={LABEL}>{t('Scan roots')}<textarea className={FIELD + ' w-full'} value={scan}
        onChange={e => setScan(e.target.value)} /></label>
      <p>{t('One path per line')}</p>
      {!roots(scan).length && <p>{t('No scan performed')}</p>}
      <label className={LABEL}>{t('Base revision')} <input className={FIELD} value={ref} onChange={e => setRef(e.target.value)} /></label>
    </> : <>
      {target === 'tier' && <>
        {tiers.length > 0 && <PillGroup label={t('Tiers')} wrap value={tier} onChange={pick} options={tiers.map(name => [name, name])} />}
        <FreeChoice label={t('Tier')} options={tiers} value={tier} change={name => {
          if (tiers.includes(name)) pick(name)
          else setTier(name)
        }} />
      </>}
      <ModelFields value={value} change={change} tiers={target === 'tier' ? undefined : tiers} />
    </>}
    <Button variant="primary" onClick={prepare} disabled={!permission.allowed || !valid}>{t('Review changes')}</Button>
    {!permission.allowed && <p>{permission.reason ?? t('Unavailable')}</p>}
  </ReviewModal>
}
