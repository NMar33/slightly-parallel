import { locale, t } from '../../i18n/scope/pages'
import { waitAge } from '../../lib/waitingMessages'
import { usePingStatuses, type Status } from './pingStatuses'

export function pingDraftWait(status: Status | undefined, now: number) {
  return status?.state === 'waiting_draft'
    ? [t('Ping waiting'), t('Your draft is in the input line'), waitAge((now - Date.parse(status.waiting_since)) / 1000)].filter(Boolean).join(' · ')
    : undefined
}

/** Shared by the roster and the record card opened from a terminal. */
export function PingStatus({ agentId }: { agentId: string }) {
  const { data, dataUpdatedAt } = usePingStatuses()
  if (data === undefined) return null
  const status = data[agentId]
  if (status?.state === 'waiting_draft') {
    return <span className="block text-11 text-secondary">{pingDraftWait(status, dataUpdatedAt)}</span>
  }

  const reason = status ? {
    eligible: t('Eligible for the next check'),
    scheduled: '',
    quiet_hours: t('Quiet hours'),
    waiting_idle: t('Waiting for the agent to finish'),
    waiting_input: t('Waiting for input verification'),
    unavailable: t('Terminal unavailable for keep-alive'),
    unknown: t('Keep-alive status unavailable'),
  }[status.state] : t('Off')
  const next = status?.next_at && status.state !== 'eligible'
    ? t('Earliest check {when}', { when: new Date(status.next_at).toLocaleString(locale(), {
      month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    }) })
    : ''
  return (
    <span className="block text-11 text-secondary">
      {[t('Keep-alive'), reason, next].filter(Boolean).join(' · ')}
    </span>
  )
}
