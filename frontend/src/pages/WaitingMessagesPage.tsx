import { Link } from 'react-router-dom'
import { MessagesSquare } from 'lucide-react'
import { Badge } from '../components/primitives/Badge'
import { PageHeader } from '../components/PageHeader'
import { ErrorBanner, LoadingSkeleton } from '../components/states'
import { scoped, locale } from '../i18n'
import { DraftRecovery, ForceDeliveryNotice, useSavedDrafts } from '../features/terminal/DraftRecovery'
import { deliveryLabel, whyWaiting } from '../lib/messages'
import { useWaitingMessages, waitAge } from '../lib/waitingMessages'
import { isProgram } from '../lib/programs'

const { t } = scoped('messages')

export default function WaitingMessagesPage() {
  const waiting = useWaitingMessages()
  const drafts = useSavedDrafts()
  const savedDrafts = drafts.data?.drafts ?? []
  const forceNotice = drafts.data?.force_delivery_notice
  const noticeIdx = forceNotice ? savedDrafts.findIndex((d) => d.lossy && d.agent_id === forceNotice.agent_id) : -1
  return (
    <div className="flex flex-col gap-16">
      <PageHeader icon={MessagesSquare} title={t('Messages')} tagline={t('Messages still waiting for delivery')} />
      {savedDrafts.map((draft, idx) => (
        <DraftRecovery key={`${draft.id} ${draft.copy ?? ''}`} draft={draft}
          forceNotice={idx === noticeIdx ? forceNotice : undefined} />
      ))}
      {noticeIdx < 0 && forceNotice && <ForceDeliveryNotice notice={forceNotice} />}
      {waiting.isLoading && <LoadingSkeleton variant="card" count={2} />}
      {waiting.isError && <ErrorBanner title={t('Could not load waiting messages')} onRetry={() => void waiting.refetch()} />}
      {waiting.data?.total === 0 && <p className="text-13 text-secondary">{t('No messages are waiting for delivery.')}</p>}
      {waiting.data && waiting.data.total > 0 && (
        <ul className="flex flex-col divide-y divide-border-subtle rounded-card border border-border-subtle bg-surface">
          {waiting.data.messages.map((message) => (
            <li key={message.id} className="flex flex-col gap-4 px-16 py-12">
              <div className="flex flex-wrap items-center gap-x-8 text-13">
                <span className="font-mono text-tertiary">{message.id}</span>
                <ChatLink id={message.from_agent} />
                <span aria-hidden="true">→</span>
                <ChatLink id={message.to_agent} />
                <time dateTime={message.sent_at} className="text-tertiary">
                  {(message.reason === 'draft' || message.reason === 'stall_draft_stuck') ? waitAge(message.age_seconds)
                    : new Date(message.sent_at).toLocaleString(locale())}
                </time>
                {message.delivery && message.delivery !== 'normal' && <Badge>{deliveryLabel(message.delivery)}</Badge>}
              </div>
              <p className="text-13 text-secondary">{whyWaiting(message.delivery ?? 'normal', message.reason)}</p>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function ChatLink({ id }: { id: string }) {
  if (id === 'operator') return <span>{t('Operator')}</span>
  if (id === 'notes') return <span>{t('Notes')}</span>
  // A program has no chat and no agent page: its id, labelled.
  if (isProgram(id)) return <span>{id} <span className="text-11 text-tertiary">· {t('program')}</span></span>
  return <Link to={`/agent/${encodeURIComponent(id)}`} className="hover:underline">{id}</Link>
}
