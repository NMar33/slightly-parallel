import { useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ApiError } from '../../lib/getJson'
import { label, Stamp } from './Display'
import { ReviewModal } from './GraphReview'
import { useReview } from './commands'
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
  const state = useReview(view.project, close)
  const { edit, preview, save, review, back } = state
  const [initial] = useState(resource)
  const [to, target] = useState('')
  const [place, locate] = useState('')
  const [address, identify] = useState(candidate?.address ?? '')
  const [purpose, explain] = useState('')
  const [work, link] = useState('')
  const [term, choose] = useState('')
  const [date, until] = useState('')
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
    && (!expiry || (term && (term !== 'date' || Number.isFinite(Date.parse(date)))))
  function prepare() {
    if (!valid) return
    const body: Record<string, unknown> = { action }
    if (initial) Object.assign(body, { resource_id: initial.id, expected_version: initial.version })
    if (agent && to) body.to = to
    if (register) Object.assign(body, candidate ? { kind: candidate.kind, address: candidate.address,
      ...(candidate.repository && { repository: candidate.repository }) } : { kind: 'environment', address: address.trim() }, { purpose: purpose.trim(),
      work_ids: work.split(/[\s,]+/).filter(Boolean) })
    if (expiry) body.expires_at = term === '∞' ? null : term === 'date' ? new Date(date).toISOString()
      : new Date(Date.now() + Number(term) * 3600000).toISOString()
    if (usage && place) body.workspace_id = place
    if (release) body.reason = purpose.trim()
    review({ op: 'ops_resource', body })
  }
  const error = save.error ?? preview.error
  const owner = error instanceof ApiError && error.status === 409 ? (error.body as { owner_id?: unknown })?.owner_id : null
  const draft = preview.data
  const result = save.data ?? draft
  const complete = draft?.preview && Number.isSafeInteger(draft.cursor) && draft.resource_id &&
    (!initial || draft.resource_id === initial.id) && (!(release || action === 'transfer') || Number.isSafeInteger(draft.remaining_users))
  const failure = save.refusal ?? preview.refusal
  const confirmation = edit && <>
    {agent && <p>{candidate ? t('Responsible agent') : t('Agent')} · {to || !candidate ? who(to) : t('Operator')}</p>}
    {usage && <p>{place || t('Without a workspace')}</p>}
    {(register || release) && <p className="break-words">{purpose} {work}</p>}
    {expiry && <p>{t('Expires')} · {edit.body.expires_at ? <Stamp at={String(edit.body.expires_at)} /> : '∞'}</p>}
    {preview.isPending && <p role="status">{t('Preview')}…</p>}
    {failure && <p role="alert">{failure} {typeof owner === 'string' && who(owner)}</p>}
    {draft && !complete && <p role="alert">{t('Preview incomplete')}</p>}
    {complete && result && <>
      <p>{result.resource_id} {result.status && label(result.status === 'review' ? 'resource_review' : result.status)}</p>
      {draft.changes?.length === 0 && <p>{t('Already recorded')}</p>}
      {result.remaining_users != null && <p>{t('Remaining users')} · {result.remaining_users}</p>}
      {release && <p>{result.remaining_users ? t('Only your use ends. The resource stays registered.') : t('No files will be deleted.')}</p>}
      {action === 'transfer' && <p>{t('Write access will not change.')}</p>}
    </>}
    {save.isSuccess ? <p role="status">{t('Saved resource')}</p> :
      complete && allowed && !save.isError ? <Confirm action={name} text={t('Confirm the changes shown above')}
        busy={save.isPending} cancelLabel={t('Cancel')} onNo={back} onYes={() => save.mutate({
          op: edit.op, body: { ...edit.body, expected_cursor: draft.cursor },
        })} /> : <Button disabled={save.isPending} onClick={() => { save.reset(); back() }}>{t('Back')}</Button>}
  </>
  return <ReviewModal {...{ view, state, close, confirmation }} label={name} heading={<>
    <b className="break-words">{name} · {initial?.address ?? address}</b>
    {candidate && <p className="break-words">{t('Type')} · {label(candidate.kind)}{candidate.repository && <> · {t('Repository')} · {candidate.repository}</>}</p>}
    {!save.isSuccess && !allowed && <p role="alert">{permission.reason || t('The resource changed. Open it again.')}</p>}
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
      {expiry && <label className={FIELD_LABEL}>{t('Duration')}<select className={FIELD} value={term} onChange={e => choose(e.target.value)}>
        <option value="">{t('Choose')}</option>
        {[1, 2, 3, 4, 5].map(h => <option key={h} value={h}>{t('Hours')} · {h}</option>)}
        <option value="date">{t('Date and time')}</option><option>∞</option>
      </select></label>}
      {expiry && term === 'date' && <label className={FIELD_LABEL}>{t('Date and time')}<input type="datetime-local" className={FIELD}
        value={date} onChange={e => until(e.target.value)} /></label>}
    </div>
    <Button className="self-start" variant="primary" disabled={!valid} onClick={prepare}>{t('Preview')}</Button>
  </ReviewModal>
}
