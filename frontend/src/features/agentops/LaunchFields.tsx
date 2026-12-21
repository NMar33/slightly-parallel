import { PillGroup } from '../../components/PillGroup'
import { FIELD, LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ModelFields } from './ModelFields'
import type { ModelChoice, ProjectView, TeamView } from './view'

export const launchLabel = `${LABEL} flex flex-col gap-3 min-w-0`
const grid = 'grid grid-cols-2 md:grid-cols-4 gap-8'

interface Place { type: 'worktree' | 'project'; root?: string; base?: string; branch?: string; path?: string }
export interface Options {
  role_id?: string
  hub_id?: string
  start?: string
  model: ModelChoice
  workspace?: Place
}

export function workspace(value?: Place, defaults?: Place) {
  if (!value) return defaults
  return value.type === 'worktree' && defaults?.type === 'worktree' ? { ...defaults, ...value } : value
}

export function LaunchFields({ view, team, value, change, defaults, shared }: {
  view: ProjectView; team: TeamView; value: Options; change: (next: Options) => void
  defaults?: Options; shared?: boolean
}) {
  const place = workspace(value.workspace, defaults?.workspace)
  const inheritedStart = !value.start && defaults?.start
  const roots = view.settings.create_roots ?? []
  const options = (items: { id: string; name: string }[]) => items.map(r =>
    <option key={r.id} value={r.id}>{r.name} · {r.id}</option>)
  function field(key: 'path' | 'branch' | 'base', label: string) {
    return <label className={launchLabel}>{label}
      <input className={FIELD} value={place?.[key] ?? ''} required={key !== 'base'}
        onChange={e => change({ ...value, workspace: { ...value.workspace, type: 'worktree', [key]: e.target.value } })} />
    </label>
  }
  return <>
    <div className="grid grid-cols-2 gap-12">
      <label className={launchLabel}>{t('Hub')} <select className={FIELD} required={!shared && !defaults?.hub_id}
        value={value.hub_id ?? ''} onChange={e => change({ ...value, hub_id: e.target.value || undefined })}>
        <option value="">{team.hubs.find(h => h.id === defaults?.hub_id)?.name ?? t('Choose a hub')}</option>
        {options(team.hubs)}
      </select></label>
      <label className={launchLabel}>{t('Role')} <select className={FIELD} required={!shared && !defaults?.role_id}
        value={value.role_id ?? ''} onChange={e => change({ ...value, role_id: e.target.value || undefined })}>
        <option value="">{view.roles.find(r => r.id === defaults?.role_id)?.name ?? t('Select a role')}</option>
        {options(view.roles)}
      </select></label>
    </div>
    <ModelFields className={`${grid} items-end [&>label]:flex [&>label]:flex-col [&>label]:gap-3 [&>label]:min-w-0`}
      value={value.model} change={model => change({ ...value, model })} tiers={Object.keys(view.settings.tiers ?? {})} />
    <div className="flex items-center gap-16 flex-wrap">
      <PillGroup label={inheritedStart ? t('Start') + ' · ' + t('Launch defaults') : t('Start')}
        value={value.start ?? defaults?.start ?? ''} clearable={!!value.start}
        onChange={start => change({ ...value, start: start || undefined })}
        options={[['go', t('Start now')], ['wait', t('Wait')]]} />
      <PillGroup label={t('Workspace')} value={place?.type ?? ''} clearable={!!defaults}
        onChange={type => change({ ...value, workspace: type === 'worktree' ? { type } : type === 'project' ? { type } : undefined })}
        options={[[ 'project', t('Project directory') ], ['worktree', t('New worktree')]]} />
    </div>
    {place?.type === 'worktree' && <div className={grid}>
      <label className={launchLabel}>{t('Creation roots')}
        <select className={FIELD} value={place.root ?? ''} onChange={e =>
          change({ ...value, workspace: { ...value.workspace, type: 'worktree', root: e.target.value } })}>
          <option value="">{roots[0] ?? t('Unavailable')}</option>
          {roots.map(root => <option key={root}>{root}</option>)}
        </select>
      </label>
      {field('base', t('Base revision'))}
      {!shared && <>{field('branch', t('Branch'))}{field('path', t('Relative path'))}</>}
    </div>}
  </>
}
