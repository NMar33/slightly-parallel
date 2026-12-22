import { useState } from 'react'
import { Modal } from '../../components/Modal'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { t } from '../../i18n/scope/aqua'
import { DELIVERY, deliveryHint, deliveryLabel, type Delivery } from '../../lib/messages'
import { useReview } from './commands'
import { eventLabel, withId } from './Display'
import { agentName, hubNames, type Subscription } from './graphData'
import { GraphReview } from './GraphReview'
import type { ProjectView, TeamView } from './view'

/** The events that the server sends to subscribers. */
const EVENTS = ['completed', 'checks_passed', 'escalated']
/** An answer is sent by whoever gave it, so nobody's right to interrupt covers it. */
const MODES = DELIVERY.filter(mode => mode !== 'hard')

/** A hub and an agent often share a name, so each says which it is. */
const hubLabel = (name: string) => t('Hub') + ' · ' + name
const recipientName = (view: ProjectView, team: TeamView, { recipient }: Subscription) =>
  recipient.kind === 'hub' ? hubLabel(hubNames(view, team).get(recipient.id) ?? recipient.id) : agentName(view, recipient.id)

function Editor({ view, team, subscription, close }: {
  view: ProjectView; team: TeamView; subscription?: Subscription; close: () => void
}) {
  const [base] = useState(team)
  const [recipient, address] = useState('')
  const [events, choose] = useState<string[]>([])
  const [delivery, deliver] = useState<Delivery>('soft')
  const { edit, review, preview, save, dismiss, back } = useReview(view.project, close)
  const access = view.permission(team.id, 'ops_graph')
  const title = subscription ? t('Unsubscribe') : t('Subscribe')
  const ready = access.allowed && (subscription || (recipient && events.length))
  function prepare() {
    if (!ready) return
    const kind = base.hubs.some(h => h.id === recipient) ? 'hub' : 'agent'
    review({ op: 'ops_graph', body: { team_id: base.id, expected_version: base.version, changes: [subscription
      ? { op: 'unsubscribe', subscription_id: subscription.id }
      : { op: 'subscribe', key: 'subscription', recipient: { kind, id: recipient }, events, delivery }] } })
  }
  return <Modal label={title} width="w-[640px]" isolateKeys onClose={dismiss}>
    <div className="flex flex-col gap-12 text-13">
      <h2>{title} · {base.name}</h2>
      {edit ? <GraphReview {...{ edit, view, team, close, save, preview, back }} /> : <>
        {subscription ? <strong>{recipientName(view, team, subscription)} · {subscription.events.map(eventLabel).join(', ')}</strong> : <>
          <PillGroup label={t('Recipient')} wrap value={recipient} onChange={address}
            options={[...base.hubs.map(h => [h.id, hubLabel(h.name), h.id] as const), ...view.agents.map(a => [a.id, withId(a)] as const)]} />
          <div className="flex flex-wrap gap-12">{EVENTS.map(event => <Switch key={event} label={eventLabel(event)} on={events.includes(event)}
            onChange={on => choose(EVENTS.filter(e => e === event ? on : events.includes(e)))} />)}</div>
          <PillGroup label={t('Delivery')} value={delivery} clearable={false}
            options={MODES.map(mode => [mode, deliveryLabel(mode)])} onChange={mode => deliver(mode as Delivery)} />
          <p className="text-12 text-secondary">{deliveryHint(delivery)}</p>
          <p className="text-12 text-secondary">{t('Covers the reviews that this team requested. Past reviews are not reported.')}</p>
        </>}
        {!access.allowed && <span role="alert">{access.reason || t('Unavailable')}</span>}
        <Button className="self-start" disabled={!ready} variant="primary" onClick={prepare}>{t('Review changes')}</Button>
      </>}
      <Button disabled={save.isPending} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}

/** Who is told about this team's reviews, besides those who asked for them. */
export function Subscriptions({ view, team }: { view: ProjectView; team: TeamView }) {
  const [editing, open] = useState<{ subscription?: Subscription }>()
  const canEdit = view.permission(team.id, 'ops_graph').allowed
  const rows = view.graph.subscriptions.filter(s => s.teams.includes(team.id))
  if (!rows.length && !canEdit) return null
  return <details className="mt-16 text-12">
    <summary className="cursor-pointer">{t('Subscriptions')} · {rows.length}</summary>
    {rows.map(row => <div key={row.id} className="flex flex-wrap items-center gap-8 mt-4">
      <span>{recipientName(view, team, row)} · {row.events.map(eventLabel).join(', ')} · {deliveryLabel(row.delivery)}</span>
      {canEdit && <Button size="sm" onClick={() => open({ subscription: row })}>{t('Unsubscribe')}</Button>}
    </div>)}
    {canEdit && <Button size="sm" className="mt-8" onClick={() => open({})}>{t('Subscribe')}</Button>}
    {editing && <Editor view={view} team={team} subscription={editing.subscription} close={() => open(undefined)} />}
  </details>
}
