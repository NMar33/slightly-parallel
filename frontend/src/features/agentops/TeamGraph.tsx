import { label, placeLabel, replacementLabel } from './Display'
import { Assignments } from './Assignments'
import { Availability } from './Availability'
import { Observations } from './Observations'
import { Queue, WorkTable } from './Activity'
import { Subscriptions } from './Subscriptions'
import { useEffect, useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { GraphEditor, type Selection } from './GraphEditor'
import { RetryItem } from './LaunchResults'
import { ReplaceParticipant } from './Lifecycle'
import { permission } from './lifecyclePreview'
import { OtherResources } from './Resources'
import { Routes } from './Routes'
import { Button } from '../../components/primitives/Button'
import { Card } from '../../components/primitives/Card'
import { EmptyState } from '../../components/states/EmptyState'
import { t } from '../../i18n/scope/aqua'
import type { HubView, Member, ProjectView, TeamView } from './view'

type Open = (session: string) => void

/** What a built-in role already says about its place. */
const ROLE_PURPOSE: Record<string, string> = { coordinator: 'coordinate', worker: 'work', critic: 'review' }

const purposeName = (purpose: string) => purpose === 'coordinate' ? t('Coordination') : purpose === 'work' ? t('Work')
  : purpose === 'review' ? label('review') : purpose

function Title({ name, terminal, open }: { name: string; terminal?: string; open: Open }) {
  return terminal ? <Button variant="link" size="bare" className="self-start font-semibold" onClick={() => open(terminal)}>{name}</Button>
    : <strong className="text-13 break-words">{name}</strong>
}

/** `place` is the name already standing over the card, `purpose` what else to say of the place. */
function AgentCard({ member, open, place: titled, purpose, over }: {
  member: Member; open: Open; place?: string; purpose?: string; over: boolean
}) {
  const { name, id, role, cli, model, workspace, branch, work, terminal, reason } = member
  // Nothing goes on in an archived team, whatever its agents said last.
  const state = over ? undefined : member.state
  const meta = [role, purpose, cli && cli !== 'unknown' ? cli : undefined, model].filter(Boolean).join(' · ')
  const place = [placeLabel(member.workspaceKind), workspace, branch].filter(Boolean).join(' · ')
  return (
    <div className="flex flex-col gap-4 text-12 break-words">
      {titled === undefined ? <Title name={name} terminal={terminal} open={open} />
        : name !== titled && name !== id && <span>{name}</span>}
      {member.replacement && <span>{replacementLabel(member.replacement)}</span>}
      {id !== (titled ?? name) && <code className="text-11 text-tertiary">{id}</code>}
      {meta && <span className="text-secondary">{meta}</span>}
      {place && <code className="text-11 text-secondary">{place}</code>}
      {work && <span>{work}</span>}
      {state && <span className="font-medium">{label(state.status)}</span>}
      {!over && member.wait && <span>{member.wait}</span>}
      {member.helpers && <Observations helpers={member.helpers} />}
      {reason && <span className="text-secondary">{reason}</span>}
    </div>
  )
}

interface Controls {
  team: TeamView
  view: ProjectView
  hub: HubView
  open: Open
  edit?: (selection: Selection) => void
  replace: (seat: string) => void
}

/** One place. With one participant it is one card. With several it is a pool that lists them. */
function Direction({ hub, team, view, open, edit, replace }: Controls) {
  const only = hub.members.length === 1 ? hub.members[0] : undefined
  const flat = only && !hub.failures.length ? only : undefined
  const titled = flat ?? (only?.name === hub.name ? only : undefined)
  const role = flat && view.agents.find(a => a.id === flat.id)?.role
  const replaceable = permission(view, team, 'replace').allowed && view.permission(hub.id, 'replace').allowed
  return (
    <Card data-direction={hub.id} tabIndex={-1} className="mx-8 w-[240px] flex flex-col gap-8 focus:outline-none focus:border-brand" padding="sm">
      <Title name={hub.name} terminal={titled?.terminal} open={open} />
      {!flat && <span className="text-11 text-secondary">{purposeName(hub.purpose)}</span>}
      {edit && <div className="flex flex-wrap gap-8">
        <Button size="sm" onClick={() => edit({ from: hub.id })}>{t('Edit')}</Button>
        <Button size="sm" draggable onDragStart={event => {
          event.dataTransfer.setData('application/x-agentops-hub', hub.id)
          event.dataTransfer.effectAllowed = 'link'
        }} onClick={() => edit({ from: hub.id, to: '' })}>{t('Connect')}</Button>
        {hub.members.length > 0 && view.permission(team.id, 'ops_graph').allowed &&
          <Button size="sm" onClick={() => edit({ from: hub.id, action: 'join' })}>{t('Add participant')}</Button>}
      </div>}
      <Queue view={view} team={team} hub={hub} />
      {hub.members.map(member => <div key={member.id} className="flex flex-col gap-4">
        <AgentCard over={team.status === 'archived'} member={member} open={open} place={member === titled ? hub.name : undefined}
          purpose={member === flat && ROLE_PURPOSE[role ?? ''] !== hub.purpose ? purposeName(hub.purpose) : undefined} />
        <Assignments member={member} team={team} view={view} />
        <Availability member={member} team={team} view={view} />
        {member.seat && replaceable && <Button size="sm" className="self-start" onClick={() => replace(member.seat!.id)}>{t('Replace participant')}</Button>}
      </div>)}
      {hub.blocked && <span className="text-12">{hub.blocked}</span>}
      {!hub.members.length && !hub.blocked && !hub.failures.length && <span>{t('Vacant')}</span>}
      {hub.failures.map(failure => (
        <div key={failure.id} className="flex flex-col items-start gap-4 text-12 break-words">
          <strong>{failure.name !== hub.name && failure.name + ' · '}{t('Launch failed')}</strong>
          {failure.reason}
          {team.launches.flatMap(l => l.items).filter(item => item.id === failure.id).map(item =>
            <RetryItem key={item.id} view={view} team={team} item={item} />)}
        </div>
      ))}
    </Card>
  )
}

/** The hierarchy alone determines placement. Work routes may form cycles. */
export function TeamGraph({ team, open, view, watch, add }: {
  team: TeamView; open: Open; view: ProjectView
  /** Opens the form that adds a working agent, when that is allowed. */
  add?: () => void
  /** Enables overview facts while the team view is mounted. */
  watch?: (activity: boolean) => void
}) {
  useEffect(() => {
    watch?.(true)
    return () => watch?.(false)
  }, [watch])
  const [layout, setLayout] = useState('graph')
  const [selection, edit] = useState<Selection>()
  const [replacing, replace] = useState('')
  const access = view.permission(team.id, 'ops_graph')
  const canOpen = access.allowed || view.permission(team.id, 'ops_request').allowed
  const controls = { team, view, open, edit: canOpen ? edit : undefined, replace }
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
        <div onDragOver={event => {
          if (canOpen && event.dataTransfer.types.includes('application/x-agentops-hub')) event.preventDefault()
        }} onDrop={event => {
          const from = event.dataTransfer.getData('application/x-agentops-hub')
          if (!canOpen || !ids.has(from) || from === hub.id) return
          event.preventDefault()
          edit({ from, to: hub.id })
        }}>
          <Direction hub={hub} {...controls} />
        </div>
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
      <div className="flex items-center justify-between flex-wrap gap-12 mb-12">
        <div>
          <h2 className="text-16 m-0">{team.name}</h2>
          {team.projects.length > 1 && <p className="text-12 text-secondary m-0">{t('Projects')} · {team.projects.join(', ')}</p>}
        </div>
        <div className="flex items-center flex-wrap gap-12">
          <PillGroup label={t('View')} clearable={false} value={layout} onChange={setLayout}
            options={[[ 'graph', t('Graph') ], [ 'list', t('List') ]]} />
          {canOpen ? <Button onClick={() => edit({})}>{access.allowed ? t('Edit graph') : t('Request now')}</Button> : access.reason}
        </div>
      </div>
      {selection && <GraphEditor initial={selection} team={team} view={view} close={() => edit(undefined)} />}
      {replacing && <ReplaceParticipant initialSeat={replacing} team={team} view={view} close={() => replace('')} />}
      <WorkTable team={team} open={open} view={view} />
      <div className="mt-16">
        {team.hubs.length
          ? layout === 'graph'
            ? <ul data-hierarchy className="flex items-start w-max mx-auto p-0">{children.get('')?.map(branch)}</ul>
            : <ul className="flex flex-col gap-8 p-0">{team.hubs.map(hub => <li key={hub.id}>
              <Direction hub={hub} {...controls} />
            </li>)}</ul>
          : <EmptyState title={t('Empty team')} subtitle={t('No agents assigned yet.')}
            cta={add && { label: t('Add current agent'), onClick: add }} />}
      </div>
      <Routes graph={layout === 'graph'} activity view={view} team={team} edit={canOpen ? edit : undefined} />
      <Subscriptions view={view} team={team} />
      {view.registry && <OtherResources team={team} view={view} />}
    </section>
  )
}
