import { useRef, useState, type InputHTMLAttributes } from 'react'
import type { ProjectView, AgentOption, Values } from './view'
import { useReview } from './commands'
import { RoleFields, roleLabel } from './RoleFields'
import { validChoice } from './ModelFields'
import { label, PermissionNames, Stamp } from './Display'
import { ReviewModal, wordsOf } from './GraphReview'
import { t } from '../../i18n/scope/aqua'
import { useFormValidation } from '../../hooks/useFormValidation'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { PillGroup } from '../../components/PillGroup'

const assemble = ['graph', 'spawn', 'manage', 'create_resource', 'connect']
const tokens = (value: string) => value.split(/[,\s]+/).filter(Boolean)
const available = [...assemble, 'transfer', 'catalog', 'delegate', 'redelegate', 'hard', 'cli_answer']

export function Access({ view, agent, close }: { view: ProjectView; agent: AgentOption; close: () => void }) {
  const validation = useFormValidation()
  const state = useReview(view.project, close)
  const { preview, save, review } = state
  const [role, setRole] = useState(agent.role ?? '')
  const [grant, setGrant] = useState(false)
  const [actions, setActions] = useState(assemble)
  const [delegable, delegate] = useState<string[]>([])
  const [classes, setClasses] = useState('')
  const answers = actions.includes('cli_answer') ? tokens(classes) : undefined
  const [models, restrict] = useState('')
  const [limit, cap] = useState('')
  const [roleScope, restrictRole] = useState('')
  const [scope, setScope] = useState('')
  const [hours, setHours] = useState<string>()
  const [version] = useState(agent.roleVersion)
  const [overrides, change] = useState<Values>({})
  const [individual, expand] = useState(false)
  const [upgrade, apply] = useState(false)
  const permission = view.permission(agent.id, 'ops_access')
  const supported = view.permission('project', 'preview_access').allowed
  const [advanced] = useState(supported)
  const changed = version !== agent.roleVersion || advanced !== supported
  const title = t('Role and permissions')
  const template = view.roles.find(option => option.id === role)
  const newer = role === agent.role && agent.templateVersion != null && template?.version !== agent.templateVersion
  const assign = !advanced || role !== agent.role || upgrade
  const patch = !!role && (!grant || assign || Object.keys(overrides).length > 0)
  const valid = permission.allowed && !changed && (template || (advanced && grant)) && (!grant || (actions.length > 0 && answers?.length !== 0)) && validChoice(overrides)
  const remaining = Object.keys({ ...agent.overrides, ...overrides }).filter(key => overrides[key] !== null)
  return <ReviewModal label={title} state={state} view={view} close={close} heading={<>
    <h2>{title} · {agent.name}</h2>
    <code>{agent.id}</code>
    <p>{t('The role applies to this agent in all teams and projects. Assigning a role does not grant permissions.')}</p>
  </>}>
    <form noValidate onChange={validation.clear} className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (save.isPending || !valid || !validation.validate(event.currentTarget)) return
      const body = {
        to: agent.id, role_id: assign && role || undefined,
        expected_role_version: advanced && assign ? template?.version : undefined,
        expected_version: patch ? version : undefined, overrides: advanced && patch ? overrides : undefined,
        grant: grant ? { actions, delegable: delegable.length ? delegable : undefined,
          scope: { ...grantScope(view, scope),
            role_ids: roleScope ? [roleScope] : undefined,
            models: models.trim() ? tokens(models) : undefined, answer_classes: answers,
            limits: limit ? { spawn: Number(limit) } : undefined },
          duration_seconds: grantSeconds(hours) } : undefined,
      }
      if (advanced) review({ op: 'ops_access', body })
      else save.mutate({ op: 'ops_access', body }, { onSuccess: close })
    }}>
      {agent.grants.map(g => <div key={g.id} className="flex flex-col gap-4 break-words">
        <GrantInfo grant={g} view={view} />
        {advanced && <Button disabled={!permission.allowed} onClick={() => review({ op: 'ops_access', body: {
          revoke_id: g.id, expected_version: g.version, to: agent.id,
        } })}>{t('Revoke')}</Button>}
      </div>)}
      <PillGroup label={t('Role')} value={role} clearable={false} wrap options={view.roles.map(r => [r.id, r.name])}
        onChange={next => { setRole(next); apply(false) }} />
      {advanced && newer && <Switch label={t('Use latest version')} text={t('Use latest version') + ' · ' + agent.templateVersion + ' → ' + template?.version}
        on={upgrade} onChange={apply} />}
      {template && advanced && <>
        <Button onClick={() => expand(!individual)} aria-expanded={individual}>{t('Individual values')}</Button>
        {individual && <RoleFields agent={agent} template={newer && !upgrade ? {} : template.fields} values={overrides}
          change={change} clis={view.clis} tiers={Object.keys(view.settings.tiers ?? {})} />}
        {newer && !upgrade && Object.values(overrides).includes(null) &&
          <p>{t('Preview shows defaults from the pinned version.')}</p>}
        {!!remaining.length && <p>{t('Keep individual values')} · {remaining.map(roleLabel).join(', ')}</p>}
      </>}
      <label><input type="checkbox" checked={grant} onChange={e => setGrant(e.target.checked)} /> {t('Assemble a team')} · {view.project}</label>
      {grant && <>
        {actions.length === assemble.length && assemble.every(action => actions.includes(action)) && <p>{t('Manage the graph, launch and manage agents, create workspaces and connect new participants to this project.')}</p>}
        {advanced && <>
          <GrantActions actions={actions} setActions={setActions}
            removed={action => delegate(old => old.filter(k => k !== action))} />
          {answers && <label className={FIELD_LABEL}>{t('CLI answer classes')}
            <input className={FIELD} required value={classes} onChange={e => setClasses(e.target.value)} />
          </label>}
          <PillGroup label={t('Scope')} value={scope} onChange={setScope} clearable={false} wrap
            options={[[ '', view.project ], ...view.teams.map(team => [team.id, team.name] as const)]} />
          <PillGroup label={t('Role')} value={roleScope} onChange={restrictRole} clearable={false} wrap
            options={[['', t('All')], ...view.roles.map(r => [r.id, r.name] as const)]} />
          <div className={FIELD_GRID}>
            <label className={FIELD_LABEL}>{t('Models')} <input className={FIELD} value={models} onChange={e => restrict(e.target.value)} /></label>
            <label className={FIELD_LABEL}>{t('Launch limit')} <input type="number" min="0" className={FIELD}
              {...validation.field('limit')} value={limit} onChange={e => cap(e.target.value)} /></label>
          </div>
          <p>{t('Delegable actions')}</p>
          <div className="flex flex-wrap gap-8">{actions.map(action => <Switch key={action}
            label={t('Delegable actions') + ' · ' + label(action)} title={action} text={label(action)} on={delegable.includes(action)}
            onChange={on => delegate(old => on ? [...old, action] : old.filter(k => k !== action))} />)}</div>
        </>}
        <div className={FIELD_GRID}>
          <GrantDuration hours={hours} field={validation.field('hours')} change={setHours} />
        </div>
      </>}
      {changed && <p role="alert">{t('The role changed. Reopen to review the latest version.')}</p>}
      {permission.reason && <p>{permission.reason}</p>}
      {validation.error}
      {save.refusal && <p role="alert">{save.refusal}</p>}
      <Button className="self-start" type="submit" variant="primary" disabled={!valid || preview.isPending || save.isPending}>
        {/* Nothing is saved yet: the changes are shown first. */}
        {advanced ? t('Review changes') : grant ? t('Confirm role and permissions') : t('Save role')}
      </Button>
    </form>
  </ReviewModal>
}

/** What a grant covers: this project, and one of its teams when it is named. */
export const grantScope = (view: ProjectView, team?: string) =>
  ({ projects: [view.project], team_ids: team ? [team] : undefined })

export const grantSeconds = (hours?: string) => hours === undefined ? undefined : Number(hours) * 3600

/** Until revoked, or for a number of hours counted from the moment it is given. */
export function GrantDuration({ hours, change, field }: {
  hours?: string; change: (hours?: string) => void; field?: InputHTMLAttributes<HTMLInputElement>
}) {
  const last = useRef('1')
  return <>
    <label className={FIELD_LABEL}>{t('Duration')}
      <select className={FIELD} value={hours === undefined ? '' : 'limited'} onChange={e => change(e.target.value ? last.current : undefined)}>
        <option value="">{t('Until revoked')}</option>
        <option value="limited">{t('For a limited time')}</option>
      </select>
    </label>
    {hours !== undefined && <label className={FIELD_LABEL}>{t('Hours')} <input className={FIELD} {...field} type="number" min="1" required value={hours} onChange={e => { last.current = e.target.value; change(e.target.value) }} /></label>}
  </>
}

export function GrantActions({ actions, setActions, removed, allowAnswers = true }: {
  actions: string[]; setActions: (actions: string[]) => void; removed?: (action: string) => void; allowAnswers?: boolean
}) {
  return <>
    <div className="flex flex-wrap gap-8">{available.filter(action => allowAnswers || action !== 'cli_answer').map(action =>
      <Switch key={action} label={label(action)} title={action} on={actions.includes(action)}
        disabled={action === 'manage' && actions.includes('spawn')} onChange={on => {
          setActions(on ? [...new Set([...actions, action, ...(action === 'spawn' ? ['manage'] : [])])] : actions.filter(k => k !== action))
          if (!on) removed?.(action)
        }} />)}</div>
    {actions.includes('spawn') && <p>{t('Launching agents also grants permission to manage them.')}</p>}
  </>
}

export function GrantInfo({ grant: g, view }: { grant: AgentOption['grants'][number]; view: ProjectView }) {
  const { display } = wordsOf(view)
  return <>
    <span><PermissionNames actions={g.actions} /> · {g.expires
      ? <Stamp at={g.expires} />
      : t('Until revoked')}</span>
    <span>{t('Granted by')} · {display(g.issuer)} {g.parent && ' · ' + g.parent}</span>
    {g.scope && <span>{display(g.scope)}</span>}
  </>
}
