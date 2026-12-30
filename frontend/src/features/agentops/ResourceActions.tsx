import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ApiError } from '../../lib/getJson'
import { label } from './Display'
import { ExpiryFields, expiresAt, NO_TERM, validTerm } from './Expiry'
import { ActionModal } from './GraphReview'
import { useCommand } from './commands'
import type { Candidate, Resource } from './registryData'
import type { ProjectView } from './view'

type Props = { view: ProjectView; resource?: Resource; who: (id: string | null) => string }
const actions = ['extend', 'use', 'stop_use', 'transfer', 'release']
export const title = (action: string) => label('registry_' + action)

export function ResourceActions(props: Props) {
  const [selected, select] = useState('')
  return <div className="flex flex-wrap gap-6">
    {(props.resource ? actions : ['register']).map(action => {
      const access = props.view.permission(props.resource?.id ?? 'project', action)
      if (!access.allowed && !access.reason) return null
      return <div key={action}>
        <Button disabled={!access.allowed} onClick={() => select(action)}>{title(action)}</Button>
        {access.reason && <p>{access.reason}</p>}
      </div>
    })}
    {selected && <Editor {...props} action={selected} close={() => select('')} />}
  </div>
}

/** A scan candidate fills in what is registered. Without one, register describes an environment. */
export function Editor({ view, resource, candidate, who, action, close }: Props & { candidate?: Candidate; action: string; close: () => void }) {
  const command = useCommand(view.project)
  const [initial] = useState(resource)
  const [to, target] = useState('')
  const [place, locate] = useState('')
  const [address, identify] = useState(candidate?.address ?? '')
  const [purpose, explain] = useState('')
  const [work, link] = useState('')
  const [term, choose] = useState(NO_TERM)
  const register = action === 'register'
  const name = title(candidate ? 'register_candidate' : action)
  const release = action === 'release'
  const usage = action === 'use' || action === 'stop_use'
  const expiry = register || action === 'extend'
  const agent = register || usage || action === 'transfer'
  const permission = view.permission(initial?.id ?? 'project', action)
  const changed = initial?.version !== resource?.version
  const allowed = !changed && permission.allowed
  const data = view.registry!
  const valid = allowed && (!agent || to || candidate) && (!register || address.trim()) && (!(register || release) || purpose.trim())
    && (!expiry || validTerm(term))
  function submit() {
    if (!valid || command.isPending) return
    const body: Record<string, unknown> = { action }
    if (initial) Object.assign(body, { resource_id: initial.id, expected_version: initial.version })
    if (agent && to) body.to = to
    if (register) Object.assign(body, candidate ? { kind: candidate.kind, address: candidate.address,
      ...(candidate.repository && { repository: candidate.repository }) } : { kind: 'environment', address: address.trim() }, { purpose: purpose.trim(),
      work_ids: work.split(/[\s,]+/).filter(Boolean) })
    if (expiry) body.expires_at = expiresAt(term)
    if (usage && place) body.workspace_id = place
    if (release) body.reason = purpose.trim()
    command.mutate({ op: 'ops_resource', body }, { onSuccess: close })
  }
  const error = command.error
  const owner = error instanceof ApiError && error.status === 409 ? (error.body as { owner_id?: unknown })?.owner_id : null
  return <ActionModal label={name} busy={command.isPending} close={close} heading={<>
    <b className="break-words">{name} · {initial?.address ?? address}</b>
    {candidate && <p className="break-words">{t('Type')} · {label(candidate.kind)}{candidate.repository && <> · {t('Repository')} · {candidate.repository}</>}</p>}
    {!allowed && <p role="alert">{permission.reason || t('The resource changed. Open it again.')}</p>}
  </>}>
    <div className={`${FIELD_GRID} items-end`}>
      {register && !candidate && <label className={FIELD_LABEL}>{t('Environment identifier')}<input className={FIELD} value={address} onChange={e => identify(e.target.value)} /></label>}
      {agent && <label className={FIELD_LABEL}>{candidate ? t('Responsible agent') : t('Agent')}<select className={FIELD} value={to} onChange={e => target(e.target.value)}>
        <option value="">{candidate ? t('Operator') : t('Choose')}</option>
        {[...data.names.keys()].map(id => <option value={id} key={id}>{who(id)}</option>)}
      </select></label>}
      {usage && <label className={FIELD_LABEL}>{label('workspace')}<select className={FIELD} value={place} onChange={e => locate(e.target.value)}>
        <option value="">{t('Without a workspace')}</option>
        {data.workspaces.map(w => <option key={w.id} value={w.id}>{w.id} · {w.directory}</option>)}
      </select></label>}
      {(register || release) && <label className={`${FIELD_LABEL} col-span-full`}>{release ? t('Reason') : t('Purpose')}
        <textarea className={FIELD} value={purpose} onChange={e => explain(e.target.value)} /></label>}
      {register && <label className={FIELD_LABEL}>{t('Work IDs (optional)')}<input className={FIELD} value={work} onChange={e => link(e.target.value)} /></label>}
      {expiry && <ExpiryFields value={term} change={choose} />}
    </div>
    {release && <p className="text-12 text-secondary">{t('No files will be deleted.')}</p>}
    {action === 'transfer' && <p className="text-12 text-secondary">{t('Write access will not change.')}</p>}
    {command.refusal && <p role="alert">{command.refusal} {typeof owner === 'string' && who(owner)}</p>}
    <Button className="self-start" variant="primary" disabled={!valid || command.isPending} onClick={submit}>{name}</Button>
  </ActionModal>
}
