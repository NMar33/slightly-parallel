import { PillGroup } from '../../components/PillGroup'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { agentToolSlugOf, canFork } from '../../utils/agentLabel'
import { ModelFields } from './ModelFields'
import { AgentOptions, label as named } from './Display'
import { LIVE_STATUSES } from './registryData'
import { WORKSPACE_KINDS, type ModelChoice, type ProjectSettings, type ProjectView, type TeamView, type WorkspaceKind } from './view'

interface Place {
  type: WorkspaceKind; root?: string; base?: string; branch?: string; path?: string
  access?: string; resource_id?: string; purpose?: string
}
const kinds: Record<WorkspaceKind, string> = {
  project: t('Project directory'), directory: t('New folder'), worktree: t('New worktree'), existing: t('Ready workspace'),
}
const FOLDER = 'folder'

/** Folders the Registry already knows, as its table names them. */
export function registered(view: ProjectView) {
  return view.registry?.resources.filter(r => ['directory', 'worktree'].includes(r.kind) && LIVE_STATUSES.some(status => status === r.status)) ?? []
}
/** The launch modes of the server contract. */
const MODES = ['new', 'fork', 'inherit'] as const
export type LaunchMode = typeof MODES[number]

export interface Options {
  mode?: LaunchMode
  source_agent_id?: string
  role_id?: string
  hub_id?: string
  start?: string
  model: ModelChoice
  workspace?: Place
}

export function workspace(value?: Place, defaults?: Place) {
  if (!value) return defaults
  return defaults?.type === value.type ? { ...defaults, ...value } : value
}

/** The server checks this only after the launch has started, and its preview does not. */
export function creationBlock(place: Place | undefined, settings: ProjectSettings) {
  if (!place || place.type === 'project') return
  if (place.type === 'existing') return settings.registry ? undefined : t('To use a ready workspace, turn on Registry.')
  if (!settings.registry || !settings.create_roots?.length) {
    const field = t('Creation roots')
    return place.type === 'directory' ? t('To create a new folder, turn on Registry and fill in "{field}".', { field })
      : t('To create a new worktree, turn on Registry and fill in "{field}".', { field })
  }
  if (place.type === 'worktree' && !place.base?.trim() && !settings.base) {
    return t('Fill in "{field}" here or in "{settings}".', { field: t('Base revision'), settings: t('Registry settings') })
  }
}

export function LaunchFields({ view, team, value, change, defaults, shared }: {
  view: ProjectView; team: TeamView; value: Options; change: (next: Options) => void
  defaults?: Options; shared?: boolean
}) {
  const place = workspace(value.workspace, defaults?.workspace)
  const inheritedStart = !value.start && defaults?.start
  const ready = place?.type === 'existing'
  const roots = [...new Set([...view.settings.create_roots ?? [], ...(ready ? view.settings.scan_roots ?? [] : [])])]
  const known = ready ? registered(view) : []
  const chosen = known.find(r => r.id === place?.resource_id)
  const blocked = !shared && creationBlock(place, view.settings)
  function update(patch: Partial<Place>) {
    if (place) change({ ...value, workspace: { ...value.workspace, type: place.type, ...patch } })
  }
  const options = (items: { id: string; name: string }[]) => items.map(r =>
    <option key={r.id} value={r.id}>{r.name} · {r.id}</option>)
  function field(key: 'path' | 'branch' | 'base' | 'purpose', label: string) {
    return <label className={FIELD_LABEL}>{label}
      <input className={FIELD} value={place?.[key] ?? ''} required={key !== 'base'}
        onChange={e => update({ [key]: e.target.value })} />
    </label>
  }
  return <>
    <div className="grid grid-cols-2 gap-12">
      <label className={FIELD_LABEL}>{t('Hub')} <select className={FIELD} required={!shared && !defaults?.hub_id}
        value={value.hub_id ?? ''} onChange={e => change({ ...value, hub_id: e.target.value || undefined })}>
        <option value="">{team.hubs.find(h => h.id === defaults?.hub_id)?.name ?? t('Choose a hub')}</option>
        {options(team.hubs)}
      </select></label>
      <label className={FIELD_LABEL}>{t('Role')} <select className={FIELD} required={!shared && !defaults?.role_id}
        value={value.role_id ?? ''} onChange={e => change({ ...value, role_id: e.target.value || undefined })}>
        <option value="">{view.roles.find(r => r.id === defaults?.role_id)?.name ?? t('Select a role')}</option>
        {options(view.roles)}
      </select></label>
    </div>
    {value.mode !== 'fork' && <ModelFields value={value.model} change={model => change({ ...value, model })} tiers={Object.keys(view.settings.tiers ?? {})} />}
    <div className="flex items-center gap-16 flex-wrap">
      <PillGroup label={inheritedStart ? t('Start') + ' · ' + t('Launch defaults') : t('Start')}
        value={value.start ?? defaults?.start ?? ''} clearable={!!value.start}
        onChange={start => change({ ...value, start: start || undefined })}
        options={[['go', t('Start now')], ['wait', t('Wait')]]} />
      <PillGroup label={t('Workspace')} value={place?.type ?? ''} clearable={!!defaults}
        onChange={type => change({ ...value, workspace: type ? { type: type as WorkspaceKind } : undefined })}
        // The server checks the defaults as a whole launch, so a ready workspace is chosen for each agent.
        options={WORKSPACE_KINDS.filter(kind => !shared || kind !== 'existing').map(kind => [kind, kinds[kind]] as const)} />
    </div>
    {blocked && <p role="alert">{blocked}</p>}
    {ready && <div className={FIELD_GRID}>
      <label className={`${FIELD_LABEL} col-span-2`}>{t('Working folder')}
        <select className={FIELD} required value={place.resource_id ?? (place.root === undefined ? '' : FOLDER)} onChange={e => {
          const id = e.target.value
          change({ ...value, workspace: { type: 'existing', access: place.access,
            ...(id === FOLDER ? { root: roots[0] } : id && { resource_id: id }) } })
        }}>
          <option value="">{t('Choose')}</option>
          <optgroup label={t('Registered workspace')}>
            {known.map(r => <option key={r.id} value={r.id}>{[r.address, r.purpose].filter(Boolean).join(' · ')}</option>)}
          </optgroup>
          {roots.length > 0 && <option value={FOLDER}>{t('Another folder')}</option>}
        </select>
      </label>
      <label className={FIELD_LABEL}>{t('Access')}
        <select className={FIELD} required value={place.access ?? ''} onChange={e => update({ access: e.target.value || undefined })}>
          <option value="">{t('Choose')}</option>
          {['reader', 'writer'].map(access => <option key={access} value={access}>{named(access)}</option>)}
        </select>
      </label>
      {chosen && <code className="col-span-full text-12 text-secondary [overflow-wrap:anywhere]">{chosen.address}</code>}
      {place.access === 'reader' && <p className="col-span-full text-12 text-secondary">{t('Read access is an instruction to the agent. SP does not block writes.')}</p>}
    </div>}
    {place && (ready ? place.root !== undefined : place.type !== 'project') && <div className={FIELD_GRID}>
      <label className={FIELD_LABEL}>{ready ? t('Allowed roots') : t('Creation roots')}
        <select className={FIELD} value={place.root ?? ''} onChange={e => update({ root: e.target.value })}>
          {!ready && <option value="">{roots[0] ?? t('Unavailable')}</option>}
          {roots.map(root => <option key={root}>{root}</option>)}
        </select>
      </label>
      {place.type === 'worktree' && field('base', t('Base revision'))}
      {!shared && <>{place.type === 'worktree' && field('branch', t('Branch'))}{field('path', t('Relative path'))}{ready && field('purpose', t('Purpose'))}</>}
    </div>}
  </>
}

/** What the new chat starts with. A fork keeps the CLI and model of its source, so it has no model fields. */
export function ContextFields({ view, value, change }: {
  view: ProjectView; value: Options; change: (patch: Pick<Options, 'mode' | 'source_agent_id'>) => void
}) {
  const mode = value.mode ?? 'new'
  const sources = (next: string) => view.agents.filter(a => next !== 'fork' || canFork(agentToolSlugOf(a.id)))
  return <div className="flex items-end gap-16 flex-wrap">
    <PillGroup label={t('Context')} value={mode} clearable={false} options={MODES.map(key => [key, named(key)])}
      onChange={next => change({ mode: next as LaunchMode, source_agent_id: next !== 'new'
        && sources(next).some(a => a.id === value.source_agent_id) ? value.source_agent_id : undefined })} />
    {mode !== 'new' && <label className={FIELD_LABEL}>{t('Context source')}
      <select className={FIELD} required value={value.source_agent_id ?? ''}
        onChange={e => change({ mode, source_agent_id: e.target.value || undefined })}>
        <option value="">{t('Select agent')}</option>
        <AgentOptions agents={sources(mode)} />
      </select>
    </label>}
  </div>
}
