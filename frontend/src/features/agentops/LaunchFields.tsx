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
import { WORKSPACE_KINDS, type HubView, type ModelChoice, type ProjectSettings, type ProjectView, type TeamView, type WorkspaceKind } from './view'

export interface Place {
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
const PRIMARY_KINDS: WorkspaceKind[] = ['project', 'worktree']
const FOLDER = 'folder'
const OTHER = 'other'

/** A top-level coordinator hub (purpose="coordinate" without manager) cannot be a spawn target. */
export const isLaunchableHub = (hub: HubView) => !(hub.purpose === 'coordinate' && !hub.manager)

/** Default launch role: `'worker'`, or the first non-coordinator role, or the first role. */
export function defaultRoleId(view: ProjectView) {
  return view.roles.find(r => r.id === 'worker')?.id
    ?? view.roles.find(r => r.id !== 'coordinator' && r.name.toLowerCase() !== 'coordinator')?.id
    ?? view.roles[0]?.id
}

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

/** New worktrees and folders use server defaults automatically; only ready workspaces need Registry. */
export function creationBlock(place: Place | undefined, settings: ProjectSettings) {
  if (place?.type === 'existing') return settings.registry ? undefined : t('To use a ready workspace, turn on Registry.')
}

export function PrimaryLaunchFields({ view, value, change, defaults, shared }: {
  view: ProjectView; value: Options; change: (next: Options) => void; defaults?: Options; shared?: boolean
}) {
  const place = workspace(value.workspace, defaults?.workspace)
  const options = (items: { id: string; name: string }[]) => items.map(r =>
    <option key={r.id} value={r.id}>{withId(r)}</option>)
  const shownKinds = place && !PRIMARY_KINDS.includes(place.type)
    ? [...PRIMARY_KINDS, place.type] : PRIMARY_KINDS
  return <>
    <label className={FIELD_LABEL}>{t('Role')} <select className={FIELD} required={!shared && !defaults?.role_id}
      value={value.role_id ?? ''} onChange={e => change({ ...value, role_id: e.target.value || undefined })}>
      <option value="">{roleName(view, defaults?.role_id) ?? t('Select a role')}</option>
      {options(view.roles)}
    </select></label>
    <PillGroup label={t('Workspace')} value={place?.type ?? 'project'} clearable={false}
      onChange={type => change({ ...value, workspace: type ? { type: type as WorkspaceKind } : undefined })}
      options={shownKinds.map(kind => [kind, kinds[kind]] as const)} />
  </>
}

export function AdvancedLaunchFields({ view, team, value, change, defaults, shared }: {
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
  const hubs = team.hubs.filter(isLaunchableHub)
  function update(patch: Partial<Place>) {
    if (place) change({ ...value, workspace: { ...value.workspace, type: place.type, ...patch } })
  }
  const options = (items: { id: string; name: string }[]) => items.map(r =>
    <option key={r.id} value={r.id}>{withId(r)}</option>)
  function field(key: 'path' | 'branch' | 'base' | 'purpose' | 'repository', label: string, required = false) {
    return <label className={FIELD_LABEL}>{label}
      <input className={FIELD} value={place?.[key] ?? ''} required={required}
        onChange={e => update({ [key]: e.target.value })} />
    </label>
  }
  return <>
    <div className="grid grid-cols-2 gap-12">
      <label className={FIELD_LABEL}>{t('Hub')} <select className={FIELD}
        value={value.hub_id ?? ''} onChange={e => change({ ...value, hub_id: e.target.value || undefined })}>
        <option value="">{hubs.find(h => h.id === defaults?.hub_id)?.name ?? t('Auto-create work hub')}</option>
        {options(hubs)}
      </select></label>
      <StartChoice title={inheritedStart ? tc('ops', 'Start') + ' · ' + t('Launch defaults') : tc('ops', 'Start')}
        value={value.start ?? defaults?.start ?? 'go'} clearable={!!value.start}
        change={start => change({ ...value, start: start || undefined })} />
    </div>
    {value.mode !== 'fork' && <ModelFields value={value.model} change={model => change({ ...value, model })} clis={view.clis}
      tiers={Object.keys(view.settings.tiers ?? {})} inheritedCli={defaults?.model.cli} />}
    <PillGroup label={t('Directory')} value={place && !PRIMARY_KINDS.includes(place.type) ? place.type : ''} clearable
      onChange={type => change({ ...value, workspace: type ? { type: type as WorkspaceKind } : { type: 'project' } })}
      options={WORKSPACE_KINDS.filter(kind => !PRIMARY_KINDS.includes(kind) && (!shared || kind !== 'existing')).map(kind => [kind, kinds[kind]] as const)} />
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
      {roots.length > 0 && <label className={FIELD_LABEL}>{ready ? t('Allowed roots') : t('Creation roots')}
        <select className={FIELD} value={place.root ?? ''} onChange={e => update({ root: e.target.value || undefined })}>
          {!ready && <option value="">{roots[0]}</option>}
          {roots.map(root => <option key={root}>{root}</option>)}
        </select>
      </label>}
      {place.type === 'worktree' && <>
        <label className={FIELD_LABEL}>{t('Repository')}
          <select className={FIELD} value={typed ? OTHER : place.repository ?? ''} onChange={e =>
            update({ repository: e.target.value === OTHER ? '' : e.target.value || undefined })}>
            <option value="">{t('Project repository')}</option>
            {repositories.map(path => <option key={path}>{path}</option>)}
            <option value={OTHER}>{t('Another repository')}</option>
          </select>
        </label>
        {typed && field('repository', t('Full path'), true)}
        {field('base', t('Base revision'))}
      </>}
      {!shared && <>{place.type === 'worktree' && field('branch', t('Branch'))}{field('path', t('Relative path'))}{ready && field('purpose', t('Purpose'), true)}</>}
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

export function LaunchFields({ view, team, value, change, defaults, shared }: {
  view: ProjectView; team: TeamView; value: Options; change: (next: Options) => void
  defaults?: Options; shared?: boolean
}) {
  return <>
    <PrimaryLaunchFields view={view} value={value} change={change} defaults={defaults} shared={shared} />
    <AdvancedLaunchFields view={view} team={team} value={value} change={change} defaults={defaults} shared={shared} />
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
