import { PillGroup } from '../../components/PillGroup'
import { Switch } from '../../components/Switch'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t, tc } from '../../i18n/scope/aqua'
import { agentToolSlugOf, canFork } from '../../utils/agentLabel'
import { StartChoice } from './Assignments'
import { ExpiryFields, NO_TERM, type Term } from './Expiry'
import { ModelFields } from './ModelFields'
import { AgentOptions, label as named, withId } from './Display'
import { roleName } from './graphData'
import { isLive } from './registryData'
import { WORKSPACE_KINDS, type ModelChoice, type ProjectSettings, type ProjectView, type TeamView, type WorkspaceKind } from './view'

interface Place {
  type: WorkspaceKind; root?: string; base?: string; branch?: string; path?: string
  access?: string; resource_id?: string; purpose?: string
  /** Of a new worktree. Without it the server takes the project's own; '' waits for a path. */
  repository?: string
  /** Of a temporary workspace. null: not temporary, although the launch defaults are. */
  lifetime?: Term | null
}
const kinds: Record<WorkspaceKind, string> = {
  project: t('Project directory'), directory: t('New folder'), worktree: t('New worktree'), existing: t('Ready workspace'),
}
const FOLDER = 'folder'
const OTHER = 'other'

/** Folders the Registry already knows, as its table names them. */
export function registered(view: ProjectView) {
  return view.registry?.resources.filter(r => ['directory', 'worktree'].includes(r.kind) && isLive(r)) ?? []
}
/** Repositories the Registry has already seen, in its records and in its last scan. */
function knownRepositories({ registry }: ProjectView) {
  const rows = [...registry?.resources ?? [], ...registry?.workspaces ?? [], ...registry?.scan?.candidates ?? []]
  return [...new Set(rows.flatMap(row => row.repository || []))].sort()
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
  const repositories = place?.type === 'worktree' ? knownRepositories(view) : []
  const typed = place?.repository !== undefined && !repositories.includes(place.repository)
  const chosen = known.find(r => r.id === place?.resource_id)
  const blocked = !shared && creationBlock(place, view.settings)
  function update(patch: Partial<Place>) {
    if (place) change({ ...value, workspace: { ...value.workspace, type: place.type, ...patch } })
  }
  const options = (items: { id: string; name: string }[]) => items.map(r =>
    <option key={r.id} value={r.id}>{withId(r)}</option>)
  // The server names an empty branch or folder by the project's template. Only its preview shows the name.
  const templates = ready || shared || !view.permission(team.id, 'preview_spawn').allowed ? [] : [
    { key: 'branch', label: t('Branch'), template: place?.type === 'worktree' && view.settings.branch_template },
    { key: 'path', label: t('Relative path'), template: view.settings.path_template },
  ].filter(row => row.template)
  function field(key: 'path' | 'branch' | 'base' | 'purpose' | 'repository', label: string) {
    return <label className={FIELD_LABEL}>{label}
      <input className={FIELD} value={place?.[key] ?? ''} required={key !== 'base' && !templates.some(row => row.key === key)}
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
        <option value="">{roleName(view, defaults?.role_id) ?? t('Select a role')}</option>
        {options(view.roles)}
      </select></label>
    </div>
    {value.mode !== 'fork' && <ModelFields value={value.model} change={model => change({ ...value, model })} clis={view.clis} tiers={Object.keys(view.settings.tiers ?? {})} />}
    <div className="flex items-center gap-16 flex-wrap">
      <StartChoice title={inheritedStart ? tc('ops', 'Start') + ' · ' + t('Launch defaults') : tc('ops', 'Start')}
        value={value.start ?? defaults?.start ?? ''} clearable={!!value.start}
        change={start => change({ ...value, start: start || undefined })} />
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
      {place.type === 'worktree' && <>
        <label className={FIELD_LABEL}>{t('Repository')}
          <select className={FIELD} value={typed ? OTHER : place.repository ?? ''} onChange={e =>
            update({ repository: e.target.value === OTHER ? '' : e.target.value || undefined })}>
            <option value="">{t('Project repository')}</option>
            {repositories.map(path => <option key={path}>{path}</option>)}
            <option value={OTHER}>{t('Another repository')}</option>
          </select>
        </label>
        {typed && field('repository', t('Full path'))}
        {field('base', t('Base revision'))}
      </>}
      {!shared && <>{place.type === 'worktree' && field('branch', t('Branch'))}{field('path', t('Relative path'))}{ready && field('purpose', t('Purpose'))}
        {templates.map(({ key, label, template }) => <p key={key} className="col-span-full text-12 text-secondary [overflow-wrap:anywhere]">
          {label} · {t('Empty: a name by the template {template}', { template: String(template) })}</p>)}</>}
    </div>}
    {place && (place.type === 'directory' || place.type === 'worktree') && <>
      <Switch label={t('Temporary trial')} on={!!place.lifetime} onChange={on => update({ lifetime: on ? NO_TERM : defaults ? null : undefined })} />
      {place.lifetime && <>
        <div className={FIELD_GRID}><ExpiryFields value={place.lifetime} change={lifetime => update({ lifetime })} allowForever={false} /></div>
        <p className="text-12 text-secondary">{t('When the time is up, SP asks to check the workspace. Nothing is deleted from disk.')}</p>
      </>}
    </>}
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
