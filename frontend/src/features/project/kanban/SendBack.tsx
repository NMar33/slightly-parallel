import { useState, type FormEvent, type Ref } from 'react'
import { createPortal } from 'react-dom'

import { Modal } from '../../../components/Modal'
import { Button, toast } from '../../../components/primitives'
import { t } from '../../../i18n/scope/project'
import { postJson } from '../../../lib/getJson'
import { OPERATOR_ACTOR } from '../types'
import type { TaskRow } from './model'

import { reportStamp, type ReviewTask } from './reviewActions'

export { reviewKey, type ReviewTask } from './reviewActions'

type ReturnResult = { task: TaskRow; return_id?: string; message_error?: string }

function returnUrl(taskId: string): string {
  return `/api/tasks/${encodeURIComponent(taskId)}/send-back`
}

async function resend(taskId: string, id: string): Promise<ReturnResult> {
  const result = await postJson<ReturnResult>(returnUrl(taskId), { actor: OPERATOR_ACTOR, resend: id })
  if (result.message_error) throw new Error(result.message_error)
  return result
}

export function UnsentReturnMessages({ task, onSent }: { task: TaskRow; onSent: (task: TaskRow) => void }) {
  const ids = pendingReturnIds(task.review_outbox)
  if (!ids.length) return null
  return <ul className="flex flex-col gap-4">{ids.map((id) => (
    <UnsentReturnMessage key={id} id={id} taskId={task.id} onSent={onSent} />
  ))}</ul>
}

function pendingReturnIds(outbox: string | undefined): string[] {
  if (!outbox) return []
  try {
    const data: unknown = JSON.parse(outbox)
    if (Array.isArray(data)) return data.flatMap((item) => typeof item?.id === 'string' ? [item.id] : [])
  } catch {
    return []
  }
  return []
}

function UnsentReturnMessage({ taskId, id, onSent }: { taskId: string; id: string; onSent: (task: TaskRow) => void }) {
  const [busy, setBusy] = useState(false)
  const send = async () => {
    setBusy(true)
    try {
      const result = await resend(taskId, id)
      toast.dismiss(id)
      toast.success(t('Return message sent.'))
      onSent(result.task)
    } catch (err) {
      toast.error(t('Return message not sent.'), { description: err instanceof Error ? err.message : String(err) })
    } finally {
      setBusy(false)
    }
  }
  return (
    <li className="flex items-center gap-8 text-13 text-secondary">
      {t('Return message not sent.')}
      <Button type="button" disabled={busy} onClick={() => void send()}>{t('Resend')}</Button>
    </li>
  )
}

function offerResend(taskId: string, id: string, description: string, onSent: (task: TaskRow) => void) {
  toast.error(t('Task returned. Message not sent.'), {
    id,
    description,
    duration: Infinity,
    action: { label: t('Resend'), onClick: () => {
      void resend(taskId, id).then((result) => {
        toast.dismiss(id)
        toast.success(t('Return message sent.'))
        onSent(result.task)
      }).catch((err: unknown) => offerResend(taskId, id, err instanceof Error ? err.message : String(err), onSent))
    } },
  })
}

const REASON_MAX_CHARS = 500
const COMMENT_MAX_CHARS = 4000

export function SendBack({ task, onReturned, className, triggerRef, disabled, shortcut }: {
  task: ReviewTask
  onReturned: (task: TaskRow, returned: ReviewTask) => void
  className?: string
  triggerRef?: Ref<HTMLButtonElement>
  disabled?: boolean
  shortcut?: string
}) {
  const [selected, setSelected] = useState<ReviewTask | null>(null)
  return (
    <>
      <button ref={triggerRef} type="button" disabled={disabled} className={className ?? 'text-11 text-secondary hover:text-primary underline'}
        onClick={() => setSelected(task)}>{t('Send back')}{shortcut && <> <kbd>{shortcut}</kbd></>}</button>
      {selected && createPortal(<SendBackDialog task={selected} onClose={() => setSelected(null)}
        onReturned={(updated) => { setSelected(null); onReturned(updated, selected) }} />, document.body)}
    </>
  )
}

function SendBackDialog({ task, onClose, onReturned }: {
  task: ReviewTask
  onClose: () => void
  onReturned: (task: TaskRow) => void
}) {
  const [reason, setReason] = useState('')
  const [comment, setComment] = useState('')
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    e.stopPropagation()
    if (busy) return
    if (!reason.trim() && !confirm) {
      setConfirm(true)
      return
    }
    setBusy(true)
    setError('')
    try {
      const result = await postJson<ReturnResult>(returnUrl(task.id), {
        actor: OPERATOR_ACTOR,
        report: reportStamp(task),
        reason, comment, confirm_empty: confirm && !reason.trim(),
      })
      if (result.message_error && result.return_id) {
        offerResend(task.id, result.return_id, result.message_error, onReturned)
      } else {
        toast.success(t('Task sent back.'))
      }
      onReturned(result.task)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal label={t('Send back')} onClose={() => { if (!busy) onClose() }} isolateKeys>
      <form onSubmit={(e) => void submit(e)} className="flex flex-col gap-12">
        <h2 className="text-15 font-medium text-primary">{t('Send back')}</h2>
        <label className="flex flex-col gap-4 text-13 text-secondary">
          <span>{t('Reason for sending back')}</span>
          <textarea value={reason} onChange={(e) => { setReason(e.target.value); setConfirm(false) }}
            maxLength={REASON_MAX_CHARS} disabled={busy} rows={3}
            className="rounded-input border border-border-default bg-base px-8 py-6 text-primary" />
        </label>
        <label className="flex flex-col gap-4 text-13 text-secondary">
          <span>{t('Comment for the agent (optional)')}</span>
          <textarea value={comment} onChange={(e) => setComment(e.target.value)}
            maxLength={COMMENT_MAX_CHARS} disabled={busy} rows={2}
            className="rounded-input border border-border-default bg-base px-8 py-6 text-primary" />
        </label>
        {confirm && <p className="text-13 text-secondary">{t('Confirm sending this task back without giving a reason.')}</p>}
        {error && <p role="alert" className="text-13 text-[var(--status-red-ink)]">{error}</p>}
        <div className="flex justify-end gap-8">
          <Button type="button" onClick={onClose} disabled={busy}>{t('Cancel')}</Button>
          <Button type="submit" disabled={busy}>{confirm ? t('Send back without a reason') : t('Send back')}</Button>
        </div>
      </form>
    </Modal>
  )
}
