import { useEffect, useMemo, useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { EmptyState } from '../../components/states/EmptyState'
import { t } from '../../i18n/scope/aqua'
import { limits, PolicyEditor } from './ContextGauge'
import { pairsOf, type Focus, type Light } from './flow'
import { GraphCanvas } from './GraphCanvas'
import { GraphEditor, type Selection } from './GraphEditor'
import { Inspector } from './Inspector'
import { ReplaceParticipant } from './Lifecycle'
import { underReview } from './memberState'
import { OtherResources } from './Resources'
import { Routes, teamRoutes } from './Routes'
import { TeamNode, type Open } from './TeamNode'
import type { ProjectView, TeamView } from './view'
import { WorkDock } from './WorkDock'

function byKeyboard(element: Element) {
  try { return element.matches(':focus-visible') } catch { return false }
}

/** The team on one screen: the graph, the table under it, and the details of what was chosen on the right. */
export function TeamGraph({ team, open, view, watch, add, docked }: {
  team: TeamView; open: Open; view: ProjectView
  /** Opens the form that adds a working agent, when that is allowed. */
  add?: () => void
  /** Enables overview facts while the team view is mounted. */
  watch?: (activity: boolean) => void
  /** In a window of its own frame: the inspector stays inside this view, off the title row. */
  docked?: boolean
}) {
  useEffect(() => {
    watch?.(true)
    return () => watch?.(false)
  }, [watch])
  const [layout, setLayout] = useState('graph')
  const [selection, edit] = useState<Selection>()
  const [replacing, replace] = useState('')
  const [limiting, limit] = useState(false)
  const [pointed, point] = useState<Focus>()
  const [tabbed, tab] = useState<Focus>()
  const focus = pointed ?? tabbed
  const light: Light = target => ({
    onMouseEnter: () => point(target), onMouseLeave: () => point(undefined), onBlur: () => tab(undefined),
    // A click leaves the focus behind too, and the graph must not stay dimmed after it.
    onFocus: event => tab(byKeyboard(event.target) ? target : undefined),
  })
  const [chosen, select] = useState<Focus>()
  const access = view.permission(team.id, 'ops_graph')
  const canOpen = access.allowed || view.permission(team.id, 'ops_request').allowed
  const { routes, pairs, outside } = useMemo(() => {
    const routes = teamRoutes(view, team)
    const pairs = pairsOf(team, routes, view.graph.requests, new Set(view.graph.assignments.map(a => a.work)))
    const drawn = new Set(pairs.flatMap(pair => pair.routes))
    return { routes, pairs, outside: routes.filter(route => !drawn.has(route)) }
  }, [view, team])
  const reviewed = useMemo(() => underReview(view), [view])
  const policy = team.context
  const shared = { team, view, open, pairs, reviewed, select }
  const connect = (from: string, to: string) => edit({ from, to })
  return <div className="relative h-full">
    <section aria-label={team.name} className="h-full overflow-auto bg-base text-primary p-16">
      <div className="flex items-center justify-between flex-wrap gap-12 mb-12">
        <div>
          <h2 className="text-16 m-0">{team.name}</h2>
          {team.projects.length > 1 && <p className="text-12 text-secondary m-0">{t('Projects')} · {team.projects.join(', ')}</p>}
        </div>
        <div className="flex items-center flex-wrap gap-12">
          {team.status !== 'archived' && <Button size="sm" disabled={!access.allowed} title={t('Context limits')} onClick={() => limit(true)}>
            {t('Context')} · {limits(policy)}</Button>}
          <PillGroup label={t('View')} clearable={false} value={layout} onChange={setLayout}
            options={[[ 'graph', t('Graph') ], [ 'list', t('List') ]]} />
          {canOpen ? <Button onClick={() => edit({})}>{access.allowed ? t('Edit graph') : t('Request now')}</Button> : access.reason}
        </div>
      </div>
      {!team.hubs.length ? <EmptyState title={t('Empty team')} subtitle={t('No agents assigned yet.')}
        cta={add && { label: t('Add current agent'), onClick: add }} />
        : layout === 'graph' ? <GraphCanvas {...shared} {...{ focus, light, chosen, connect }} link={canOpen} />
          : <ul className="flex flex-wrap gap-12 m-0 p-0 list-none">{team.hubs.map(hub => <li key={hub.id}>
            <TeamNode {...{ hub, team, view, reviewed, open }} chosen={!!chosen && 'hubs' in chosen && chosen.hubs.includes(hub.id)} dim={false}
              select={() => select({ hubs: [hub.id] })} light={light({ hubs: [hub.id] })} link={canOpen} accept={from => connect(from, hub.id)} />
          </li>)}</ul>}
      <WorkDock {...{ team, view, open, focus, light, select }} />
      <Routes routes={layout === 'graph' ? outside : routes} view={view} team={team} edit={canOpen ? edit : undefined} />
      {view.registry && <OtherResources team={team} view={view} />}
    </section>
      {chosen && <Inspector {...shared} docked={docked} chosen={chosen} close={() => select(undefined)} edit={canOpen ? edit : undefined} replace={replace} />}
      {selection && <GraphEditor initial={selection} team={team} view={view} close={() => edit(undefined)} />}
      {replacing && <ReplaceParticipant initialSeat={replacing} team={team} view={view} close={() => replace('')} />}
      {limiting && <PolicyEditor {...{ view, team, policy }} close={() => limit(false)} />}
  </div>
}
