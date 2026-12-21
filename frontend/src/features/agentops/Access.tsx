import { useFormValidation } from '../../hooks/useFormValidation'
import { useState } from 'react'
import { Modal } from '../../components/Modal'
import { Button } from '../../components/primitives/Button'
import { FIELD, LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useCommand } from './commands'
import type { ProjectView, AgentOption } from './view'

const assemble = ['graph', 'spawn', 'manage', 'create_resource', 'connect']

export function Access({ view, agent, close }: { view: ProjectView; agent: AgentOption; close: () => void }) {
  const validation = useFormValidation()
  const command = useCommand(view.project)
  const [role, setRole] = useState(agent.role ?? '')
  const [grant, setGrant] = useState(false)
  const [limited, setLimited] = useState(false)
  const [hours, setHours] = useState('1')
  const [version] = useState(agent.roleVersion)
  const permission = view.permission(agent.id, 'ops_access')
  const changed = version !== agent.roleVersion
  const title = t('Role and permissions')
  const validRole = view.roles.some(option => option.id === role)
  return (
    <Modal label={title} onClose={close} isolateKeys>
      <form noValidate onChange={validation.clear} className="flex flex-col gap-12 text-13" onSubmit={event => {
        event.preventDefault()
        if (!validation.validate(event.currentTarget)) return
        if (!permission.allowed || changed || command.isPending || !validRole) return
        const body = {
          to: agent.id, role_id: role, expected_version: version,
          grant: grant ? { actions: assemble, scope: { projects: [view.project] },
            duration_seconds: limited ? Number(hours) * 3600 : undefined } : undefined,
        }
        command.mutate({ op: 'ops_access', body }, { onSuccess: close })
      }}>
        <h2>{title} · {agent.name}</h2>
        <code>{agent.id}</code>
        {agent.grants.map(g => <div key={g.id}>
          {g.actions.join(', ')} · {g.expires
            ? <time dateTime={g.expires}>{new Date(g.expires).toLocaleString()}</time>
            : t('Until revoked')}
        </div>)}
        <label className={LABEL}>{t('Role')}
          <select {...validation.field('role')} required className={FIELD} value={role} onChange={e => setRole(e.target.value)}>
            <option value="">{t('Select a role')}</option>
            {view.roles.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
          </select>
        </label>
        <p>{t('The role applies to this agent in all teams and projects. Assigning a role does not grant permissions.')}</p>
        <label><input type="checkbox" checked={grant} onChange={e => setGrant(e.target.checked)} /> {t('Assemble a team')} · {view.project}</label>
        {grant && <>
          <p>{t('Manage the graph, launch and manage agents, create workspaces and connect new participants to this project.')}</p>
          <label>{t('Duration')}
            <select className={FIELD} value={limited ? 'limited' : ''} onChange={e => setLimited(!!e.target.value)}>
              <option value="">{t('Until revoked')}</option>
              <option value="limited">{t('For a limited time')}</option>
            </select>
          </label>
          {limited && <label>{t('Hours')} <input className={FIELD} {...validation.field('hours')} type="number" min="1" required value={hours} onChange={e => setHours(e.target.value)} /></label>}
        </>}
        {changed && <p role="alert">{t('The role changed. Reopen to review the latest version.')}</p>}
        {permission.reason && <p>{permission.reason}</p>}
        {validation.error}
        {command.refusal && <p role="alert">{command.refusal}</p>}
        <div className="flex gap-8">
          <Button onClick={close}>{t('Cancel')}</Button>
          <Button type="submit" variant="primary" disabled={!permission.allowed || changed || !validRole || command.isPending}>
            {grant ? t('Confirm role and permissions') : t('Save role')}
          </Button>
        </div>
      </form>
    </Modal>
  )
}
