import { useState } from 'react'
import type { ProjectView, AgentOption, RoleOption } from './view'
import { useCommand } from './commands'
import { linesOf } from './RoleFields'
import { PermissionNames, Stamp } from './Display'
import { ActionModal, CommandError, wordsOf } from './GraphReview'
import { t } from '../../i18n/scope/aqua'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { PillGroup } from '../../components/PillGroup'

export const COORDINATOR_ACTIONS = ['graph', 'spawn', 'create_resource', 'transfer', 'catalog', 'delegate', 'hard']

export const PERMISSION_GROUPS = [
  { key: 'team', title: 'graph, spawn', label: () => t('Assemble team and launch agents'), actions: ['graph', 'spawn'] },
  { key: 'workspace', title: 'create_resource, transfer', label: () => t('Create and transfer workspaces'), actions: ['create_resource', 'transfer'] },
  { key: 'catalog', title: 'catalog, delegate', label: () => t('Manage roles and permissions'), actions: ['catalog', 'delegate'] },
  { key: 'hard', title: 'hard', label: () => t('Send urgent messages'), actions: ['hard'] },
] as const

const isCoordinator = (role?: RoleOption) => role?.id === 'coordinator'

export function Access({ view, agent, close }: { view: ProjectView; agent: AgentOption; close: () => void }) {
  const command = useCommand(view.project)
  const initialInstructions = Array.isArray(agent.overrides?.added_duties)
    ? agent.overrides.added_duties.map(String).join('\n') : ''
  const [role, setRole] = useState(agent.role ?? '')
  const [instructions, setInstructions] = useState(initialInstructions)
  const [grant, setGrant] = useState(false)
  const [actions, setActions] = useState<string[]>([])
  const [scope, setScope] = useState('')
  const [version] = useState(agent.roleVersion)
  const permission = view.permission(agent.id, 'ops_access')
  const changed = version !== agent.roleVersion
  const title = t('Role and permissions')
  const template = view.roles.find(option => option.id === role)
  const assign = role !== agent.role
  const instructionsDirty = instructions !== initialInstructions
  const patch = !!role && (assign || instructionsDirty)
  const hasGrant = grant && actions.length > 0
  const valid = permission.allowed && !changed && (!!template || hasGrant)
  return <ActionModal label={title} busy={command.isPending} close={close} heading={<>
    <h2>{title} · {agent.name}</h2>
    <code>{agent.id}</code>
  </>}>
    <form className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (command.isPending || !valid) return
      const lines = linesOf(instructions)
      const body = {
        to: agent.id,
        role_id: assign && role || undefined,
        expected_version: patch ? version : undefined,
        overrides: instructionsDirty ? { added_duties: lines.length ? lines : null } : undefined,
        ...(hasGrant
          ? { grant: { actions, scope: grantScope(view, scope) } }
          : isCoordinator(template) ? { grant: null } : {}),
      }
      command.mutate({ op: 'ops_access', body }, { onSuccess: close })
    }}>
      {agent.grants.map(g => <div key={g.id} className="flex flex-col gap-4 break-words">
        <GrantInfo grant={g} view={view} />
        <Button size="sm" className="self-start" disabled={!permission.allowed || command.isPending} onClick={() => command.mutate({ op: 'ops_access', body: {
          revoke_id: g.id, expected_version: g.version, to: agent.id,
        } }, { onSuccess: close })}>{t('Revoke')}</Button>
      </div>)}
      <PillGroup label={t('Role')} value={role} clearable={false} wrap options={view.roles.map(r => [r.id, r.name])}
        onChange={next => {
          setRole(next)
          const picked = view.roles.find(r => r.id === next)
          if (isCoordinator(picked)) {
            setGrant(true)
            setActions(COORDINATOR_ACTIONS)
          }
        }} />
      {template && <label className={FIELD_LABEL}>{t('Personal instructions')}
        <textarea className={FIELD} rows={3} value={instructions} onChange={e => setInstructions(e.target.value)} />
      </label>}
      <details open={hasGrant}>
        <summary className="cursor-pointer text-secondary">{t('Permissions')}{hasGrant ? ` · ${actions.length}` : ''}</summary>
        <div className="flex flex-col gap-10 mt-8">
          <GrantActions actions={actions} setActions={next => { setActions(next); setGrant(next.length > 0) }} />
          {hasGrant && <PillGroup label={t('Scope')} value={scope} onChange={setScope} clearable={false} wrap
            options={[[ '', view.project ], ...view.teams.map(team => [team.id, team.name] as const)]} />}
        </div>
      </details>
      {changed && <p role="alert">{t('The role changed. Reopen to review the latest version.')}</p>}
      {permission.reason && <p>{permission.reason}</p>}
      <CommandError command={command} />
      <Button className="self-start" type="submit" variant="primary" disabled={!valid || command.isPending}>
        {hasGrant ? t('Confirm role and permissions') : t('Save role')}
      </Button>
    </form>
  </ActionModal>
}

/** What a grant covers: this project, and one of its teams when it is named. */
export const grantScope = (view: ProjectView, team?: string) =>
  ({ projects: [view.project], team_ids: team ? [team] : undefined })

export function GrantActions({ actions, setActions }: {
  actions: string[]; setActions: (actions: string[]) => void
}) {
  return <div className="flex flex-col gap-8">{PERMISSION_GROUPS.map(group => {
    const on = group.actions.some(action => actions.includes(action))
    return <Switch key={group.key} label={group.label()} title={group.title} on={on}
      onChange={checked => setActions(checked
        ? [...new Set([...actions, ...group.actions])]
        : actions.filter(k => !(group.actions as readonly string[]).includes(k)))} />
  })}</div>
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
