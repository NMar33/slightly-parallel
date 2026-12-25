import { Revision } from './Display'
import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ReviewModal } from './GraphReview'
import { useReview } from './commands'
import type { ReviewRequest } from './graphData'
import type { ProjectView, Values } from './view'

const actions = {
  cancel: t('Withdraw request'), replace: t('Replace request'), handover: t('Transfer request'),
  decide: t('Record decision'), resubmit: t('Submit next round'),
}

type RequestAction = keyof typeof actions

function RequestEditor({ view, request, action, close }: {
  view: ProjectView; request: ReviewRequest; action: RequestAction; close: () => void
}) {
  const state = useReview(view.project, close)
  const [reason, explain] = useState('')
  const deciding = action === 'decide'
  const op = deciding ? 'ops_work' : 'ops_request'
  const permission = view.permission(request.id, action)
  const [job] = useState(view.graph.assignments.find(a => a.id === request.assignment))
  const [revision, update] = useState((job?.revision ?? request.revision) as Values)
  const replacing = action === 'replace'
  const next = action === 'resubmit'
  const key = revision?.kind === 'code' ? 'sha' : revision?.kind === 'note' ? 'version' : 'result_id'
  const valid = permission.allowed && (!deciding || !!reason.trim()) && (!next || !!job?.revision) &&
    (!replacing || (key === 'version' ? Number.isSafeInteger(revision?.version) && Number(revision.version) > 0
      : !!String(revision?.[key] ?? '').trim()))
  function prepare() {
    if (!valid) return
    const base = { request: request.id, expected_version: request.version, action }
    if (next && job) {
      const rule = view.graph.types.find(r => r.id === request.rules?.id)
      state.review({ op, body: {
        action: 'resubmit', request: request.id,
        assignment: job.id, work: job.work, expected_version: job.version, revision: job.revision,
        from_hub: request.from, to_hub: request.to, trigger: rule?.trigger ?? request.rules?.trigger,
        ...(request.connection ? { connection_id: request.connection } : { type_id: request.rules?.id }),
      } })
    } else {
      state.review({ op, body: deciding ? { ...base, reason: reason.trim() }
        : action === 'handover' ? base
          : { ...base, assignment: request.assignment, revision: replacing ? revision : undefined } })
    }
  }
  const label = actions[action]
  return <ReviewModal {...{ view, state, close, label }} heading={<>
    <h2>{label} · {request.id}</h2>
    <code>{request.work}</code><Revision value={request.revision} />
    {next && <div>{t('Declared revision')}<Revision value={job?.revision} /></div>}
    {replacing && <p>{t('This withdraws the old request and keeps the round.')}</p>}
  </>}>
    {deciding && <label className={FIELD_LABEL}>{t('Decision')}
      <textarea className={FIELD} value={reason} onChange={e => explain(e.target.value)} />
    </label>}
    {replacing && revision && <label className={FIELD_LABEL}>{t('Revision')} · {key}
      <input className={FIELD} type={key === 'version' ? 'number' : 'text'} min={1}
        value={String(revision[key] ?? '')} onChange={e => update({ ...revision,
          [key]: key === 'version' ? Number(e.target.value) : e.target.value })} />
    </label>}
    {next && !job?.revision && <p>{t('Select an assignment with a revision')}</p>}
    {!permission.allowed && <p role="alert">{permission.reason ?? t('Unavailable')}</p>}
    <Button className="self-start" variant="primary" disabled={!valid} onClick={prepare}>{t('Review changes')}</Button>
  </ReviewModal>
}

export function RequestButtons({ view, request }: { view: ProjectView; request: ReviewRequest }) {
  const [editing, edit] = useState<{ action: RequestAction; base: ReviewRequest }>()
  const over = ['completed', 'cancelled', 'replaced'].includes(request.status)
  return <div className="flex gap-8 flex-wrap">
    {(Object.keys(actions) as RequestAction[]).map(action => {
      const permission = view.permission(request.id, action)
      if (!permission.allowed && (!permission.reason || over)) return null
      return <div key={action}>
        <Button size="sm" disabled={!permission.allowed}
          onClick={() => edit({ action, base: request })}>{actions[action]}</Button>
        {!permission.allowed && <p>{permission.reason}</p>}
      </div>
    })}
    {editing && <RequestEditor action={editing.action} view={view} request={editing.base} close={() => edit(undefined)} />}
  </div>
}
