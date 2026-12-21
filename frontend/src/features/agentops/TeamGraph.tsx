import { Button } from '../../components/primitives/Button'
import { Card } from '../../components/primitives/Card'
import { EmptyState } from '../../components/states/EmptyState'
import { t } from '../../i18n/scope/aqua'
import type { HubView, Member, TeamView } from './view'

type Open = (session: string) => void

function AgentCard({ member, open }: { member: Member; open: Open }) {
  const { name, id, role, cli, model, workspace, branch, work, state, terminal, reason } = member
  return (
    <div className="flex flex-col gap-4 text-12 break-words">
      {terminal
        ? <Button variant="link" size="bare" className="self-start font-semibold" onClick={() => open(terminal)}>{name}</Button>
        : <strong>{name}</strong>}
      <code className="text-11 text-tertiary">{id}</code>
      <span>{[role, cli, model].filter(Boolean).join(' · ')}</span>
      {!state && !member.wait && <span>{t('Unknown')}</span>}
      {state && <span className="font-medium">{state.status} · {state.source}</span>}
      {member.wait && <span>{member.wait}</span>}
      <details>
        <summary className="cursor-pointer text-secondary">{t('Current work')}</summary>
        <div className="flex flex-col gap-4 mt-4">
          <span>{work || '—'}</span>
          {workspace && <code>{workspace}</code>}
          {branch && <code>{branch}</code>}
          {state && <time dateTime={state.at}>{new Date(state.at).toLocaleString()}</time>}
        </div>
      </details>
      {reason && <span className="text-secondary">{reason}</span>}
    </div>
  )
}

function Direction({ hub, open }: { hub: HubView; open: Open }) {
  return (
    <Card className="mx-8 w-[224px] flex flex-col gap-8" padding="sm">
      {(hub.members.length !== 1 || hub.members[0]?.name !== hub.name) &&
        <strong className="text-13 break-words">{hub.name}</strong>}
      <span className="text-11 text-secondary">{hub.purpose === 'coordinate' ? t('Coordination') : hub.purpose === 'work' ? t('Work') : hub.purpose}</span>
      {hub.members.map(member => <AgentCard key={member.id} member={member} open={open} />)}
      {hub.blocked && <span className="text-12">{hub.blocked}</span>}
      {!hub.members.length && !hub.blocked && !hub.failures.length && <span>{t('Vacant')}</span>}
      {hub.failures.map(failure => (
        <details key={failure.id} className="text-12">
          <summary className="cursor-pointer">{failure.name} · {t('Launch failed')}</summary>
          {failure.reason}
        </details>
      ))}
    </Card>
  )
}

/** The hierarchy alone determines placement. Work routes may form cycles. */
export function TeamGraph({ team, open }: { team: TeamView; open: Open }) {
  const ids = new Set(team.hubs.map(h => h.id))
  const children = new Map<string, HubView[]>()
  for (const h of team.hubs) {
    const parent = h.manager && ids.has(h.manager) ? h.manager : ''
    const siblings = children.get(parent) ?? []
    siblings.push(h)
    children.set(parent, siblings)
  }
  function branch(hub: HubView, index: number, siblings: HubView[]) {
    const reports = children.get(hub.id)
    return (
      <li key={hub.id} className="flex flex-col items-center">
        {hub.manager && ids.has(hub.manager) && (
          <svg width="100%" height="32" aria-hidden="true" className="text-tertiary" style={{ minWidth: 0 }}>
            <line x1={index ? '0' : '50%'} x2={index === siblings.length - 1 ? '50%' : '100%'} y1="1" y2="1" stroke="currentColor" />
            <line x1="50%" x2="50%" y2="32" stroke="currentColor" />
          </svg>
        )}
        <Direction hub={hub} open={open} />
        {reports && <>
          <span className="border-l border-border-default h-8" />
          <span className="text-tertiary text-11">{t('Direct reports')}</span>
          <span className="border-l border-border-default h-8" />
          <ul className="flex items-start m-0 p-0">{reports.map(branch)}</ul>
        </>}
      </li>
    )
  }
  return (
    <section aria-label={team.name} className="h-full overflow-auto bg-base text-primary p-16">
      <h2 className="text-16">{team.name}</h2>
      {team.hubs.length
        ? <ul className="flex items-start w-max mx-auto p-0">{children.get('')?.map(branch)}</ul>
        : <EmptyState title={t('Empty team')} subtitle={t('No agents assigned yet.')} />}
    </section>
  )
}
