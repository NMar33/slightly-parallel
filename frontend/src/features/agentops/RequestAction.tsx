import { Revision } from './Display'
import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ActionModal, CommandError } from './GraphReview'
import { useCommand } from './commands'
import { buildRevision, revisionText, type ReviewRequest } from './graphData'
import type { ProjectView } from './view'

const actions = {
  cancel: t('Withdraw request'), replace: t('Replace request'), handover: t('Transfer request'),
  decide: t('Record decision'), resubmit: t('Submit next round'),
}

type RequestAction = keyof typeof actions

function RequestEditor({ view, request, action, close }: {
  view: ProjectView; request: ReviewRequest; action: RequestAction; close: () => void
}) {
  const command = useCommand(view.project)
  const [reason, explain] = useState('')
  const deciding = action === 'decide'
  const op = deciding ? 'ops_work' : 'ops_request'
  const permission = view.permission(request.id, action)
  const [job] = useState(view.graph.assignments.find(a => a.id === request.assignment))
  const replacing = action === 'replace'
  const next = action === 'resubmit'
  const baseRevision = next ? job?.revision : (job?.revision ?? request.revision)
  const [revInput, setRevInput] = useState(() => revisionText(baseRevision))
  const needsRevision = (replacing || next) && !revInput.trim() && !job?.hasWorkspace
  const valid = permission.allowed && (!deciding || !!reason.trim()) && (!next || !!job) && !needsRevision
  function submit() {
    if (!valid || command.isPending) return
    const base = { request: request.id, expected_version: request.version, action }
    const rev = (replacing || next) ? buildRevision(revInput, baseRevision, job?.repository || view.project) : undefined
    if (next && job) {
      const rule = view.graph.types.find(r => r.id === request.rules?.id)
      command.mutate({ op, body: {
        action: 'resubmit', request: request.id,
        assignment: job.id, work: job.work, expected_version: job.version,
        ...(rev !== undefined ? { revision: rev } : {}),
        from_hub: request.from, to_hub: request.to, trigger: rule?.trigger ?? request.rules?.trigger,
        ...(request.connection ? { connection_id: request.connection } : { type_id: request.rules?.id }),
      } }, { onSuccess: close })
    } else {
      command.mutate({ op, body: deciding ? { ...base, reason: reason.trim() }
        : action === 'handover' ? base
          : { ...base, assignment: request.assignment, ...(replacing && rev !== undefined ? { revision: rev } : {}) } }, { onSuccess: close })
    }
  }
  const label = actions[action]
  return <ActionModal label={label} busy={command.isPending} close={close} heading={<>
    <h2>{label} · {request.id}</h2>
    <code>{request.work}</code><Revision value={request.revision} />
    {next && job?.revision != null && <div>{t('Declared revision')}<Revision value={job.revision} /></div>}
    {replacing && <p>{t('This withdraws the old request and keeps the round.')}</p>}
  </>}>
    {deciding && <label className={FIELD_LABEL}>{t('Decision')}
      <textarea className={FIELD} value={reason} onChange={e => explain(e.target.value)} />
    </label>}
    {(replacing || (next && !!job)) && <>
      <label className={FIELD_LABEL}>{t('Revision')}
        <input className={FIELD} value={revInput} placeholder={t('SHA, branch, or note ID')}
          onChange={e => setRevInput(e.target.value)} />
      </label>
      {needsRevision
        ? <p role="alert">{t('Specify a revision (SHA, branch, or note ID) — this participant has no bound workspace.')}</p>
        : <p className="text-12 text-secondary">{t('Optional: SHA, branch, or note ID. Leave empty to use current workspace HEAD.')}</p>}
    </>}
    {!permission.allowed && <p role="alert">{permission.reason ?? t('Unavailable')}</p>}
    <CommandError command={command} />
    <Button className="self-start" variant="primary" disabled={!valid || command.isPending} onClick={submit}>{label}</Button>
  </ActionModal>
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
