import { label, placeLabel, replacementLabel, Stamp } from './Display'
import { Assignments } from './Assignments'
import { GrantInfo } from './Access'
import { Availability } from './Availability'
import { Observations } from './Observations'
import { Queue, WorkTable } from './Activity'
import { Subscriptions } from './Subscriptions'
import { useEffect, useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { GraphEditor, type Selection } from './GraphEditor'
import { RetryItem } from './LaunchResults'
import { MemberResources, OtherResources } from './Resources'
import { Routes } from './Routes'
import { Button } from '../../components/primitives/Button'
import { Card } from '../../components/primitives/Card'
import { EmptyState } from '../../components/states/EmptyState'
import { t } from '../../i18n/scope/aqua'
import type { HubView, Member, ProjectView, TeamView } from './view'

type Open = (session: string) => void

function AgentCard({ member, open, named, over }: { member: Member; open: Open; named: boolean; over: boolean }) {
  const { name, id, role, cli, model, workspace, branch, work, terminal, reason } = member
  // Nothing goes on in an archived team, whatever its agents said last.
  const state = over ? undefined : member.state
  return (
    <div className="flex flex-col gap-4 text-12 break-words">
      {!named && (terminal
        ? <Button variant="link" size="bare" className="self-start font-semibold" onClick={() => open(terminal)}>{name}</Button>
        : <strong>{name}</strong>)}
      {member.replacement && <span>{replacementLabel(member.replacement)}</span>}
      <code className="text-11 text-tertiary">{id}</code>
      <span>{[role, cli, model].filter(Boolean).join(' · ')}</span>
      {!over && !state && !member.wait && !(terminal && !member.jobs?.length) && <span>{t('What it is doing is unknown')}</span>}
      {state && <span className="font-medium">{label(state.status)} · {label(state.source)}</span>}
      {!over && member.wait && <span>{member.wait}</span>}
      <details>
        <summary className="cursor-pointer text-secondary">{t('Current work')}</summary>
        <div className="flex flex-col gap-4 mt-4">
          <span>{work || '—'}</span>
          {placeLabel(member.workspaceKind)}
          {workspace && <code>{workspace}</code>}
          {branch && <code>{branch}</code>}
          {state && <Stamp at={state.at} />}
        </div>
      </details>
      {member.helpers && <Observations helpers={member.helpers} />}
      {reason && <span className="text-secondary">{reason}</span>}
    </div>
  )
}

function Grants({ view, agent }: { view: ProjectView; agent: string }) {
  const grants = view.agents.find(a => a.id === agent)?.grants ?? []
  if (!grants.length) return <p className="text-12 mt-4">{t('Permissions')} · —</p>
  return grants.map(grant => <div key={grant.id} className="flex flex-col gap-4 text-12 break-words mt-4"><GrantInfo grant={grant} view={view} /></div>)
}

interface Controls {
  team: TeamView
  view: ProjectView
  hub: HubView
  open: Open
  edit?: (selection: Selection) => void
  permissions?: ProjectView
  resources?: ProjectView
  activity?: ProjectView
  /** Given on the layers that show what participants work on. */
  work?: ProjectView
}

function Direction({ hub, team, view, open, edit, permissions, resources, activity, work }: Controls) {
  return (
    <Card data-direction={hub.id} tabIndex={-1} className="mx-8 w-[224px] flex flex-col gap-8 focus:outline-none focus:border-brand" padding="sm">
      {hub.members.length === 1 && hub.members[0].name === hub.name && hub.members[0].terminal
        ? <Button variant="link" size="bare" className="self-start font-semibold" onClick={() => open(hub.members[0].terminal!)}>{hub.name}</Button>
        : <strong className="text-13 break-words">{hub.name}</strong>}
      <span className="text-11 text-secondary">{hub.purpose === 'coordinate' ? t('Coordination') : hub.purpose === 'work' ? t('Work') : hub.purpose === 'review' ? label('review') : hub.purpose}</span>
      {edit && <div className="flex gap-8">
        <Button onClick={() => edit({ from: hub.id })}>{t('Edit')}</Button>
        <Button draggable onDragStart={event => {
          event.dataTransfer.setData('application/x-agentops-hub', hub.id)
          event.dataTransfer.effectAllowed = 'link'
        }} onClick={() => edit({ from: hub.id, to: '' })}>{t('Connect')}</Button>
      </div>}
      {activity && <Queue view={activity} team={team} hub={hub} />}
      {hub.members.map(member => <div key={member.id}>
        <AgentCard over={team.status === 'archived'} named={hub.members.length === 1 && member.name === hub.name} member={member} open={open} />
        {resources && <MemberResources member={member} view={resources} />}
        {work && <Assignments member={member} team={team} view={work} />}
        {activity && <Availability member={member} team={team} view={activity} />}
        {permissions && <Grants view={permissions} agent={member.id} />}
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
  /** Told while the activity layer is open, so its facts are read only then. */
  watch?: (activity: boolean) => void
}) {
  const [layer, setLayer] = useState('structure')
  useEffect(() => {
    if (layer !== 'activity') return
    watch?.(true)
    return () => watch?.(false)
  }, [layer, watch])
  const [layout, setLayout] = useState('graph')
  const [selection, edit] = useState<Selection>()
  const access = view.permission(team.id, 'ops_graph')
  const canOpen = access.allowed || view.permission(team.id, 'ops_request').allowed
  const controls = { team, view, open, work: layer === 'access' || layer === 'resources' ? undefined : view, resources: layer === 'resources' ? view : undefined, activity: layer === 'activity' ? view : undefined, edit: canOpen ? edit : undefined, permissions: layer === 'access' ? view : undefined }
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
      <h2 className="text-16">{team.name}</h2>
      {team.projects.length > 1 && <p className="text-12 text-secondary">{t('Projects')} · {team.projects.join(', ')}</p>}
      <div className="flex items-center flex-wrap gap-12 my-12">
        <PillGroup label={t('View')} clearable={false} value={layout} onChange={setLayout}
          options={[[ 'graph', t('Graph') ], [ 'list', t('List') ]]} />
        <PillGroup label={t('Layer')} clearable={false} value={layer} onChange={setLayer}
          options={[[ 'structure', t('Structure') ], [ 'activity', t('Activity') ], [ 'access', t('Permissions') ], [ 'resources', t('Resources') ]]} />
        {canOpen ? <Button onClick={() => edit({})}>{access.allowed ? t('Edit graph') : t('Request now')}</Button> : access.reason}
      </div>
      {selection && <GraphEditor initial={selection} team={team} view={view} close={() => edit(undefined)} />}
      {team.hubs.length
        ? layout === 'graph'
          ? <ul data-hierarchy className="flex items-start w-max mx-auto p-0">{children.get('')?.map(branch)}</ul>
          : <ul className="flex flex-col gap-8 p-0">{team.hubs.map(hub => <li key={hub.id}>
            <Direction hub={hub} {...controls} />
          </li>)}</ul>
        : <EmptyState title={t('Empty team')} subtitle={t('No agents assigned yet.')}
          cta={add && { label: t('Add current agent'), onClick: add }} />}
      <Routes graph={!!controls.activity && layout === 'graph'} activity={!!controls.activity} view={view} team={team} edit={canOpen ? edit : undefined} />
      {layer === 'structure' && <Subscriptions view={view} team={team} />}
      {controls.resources && <OtherResources team={team} view={view} />}
      {controls.activity && <WorkTable team={team} open={open} view={view} />}
    </section>
  )
}
