import { label, Revision, Details } from './Display'
import { Button } from '../../components/primitives/Button'
import { Readiness, requestStatus, routeStatus } from './Activity'
import type { Selection } from './GraphEditor'
import { hubNames, agentName, type Route } from './graphData'
import { RequestButtons } from './RequestAction'
import { t } from '../../i18n/scope/aqua'
import type { ProjectView, TeamView } from './view'

type Context = { view: ProjectView; team: TeamView; edit?: (s: Selection) => void }

/** Every hub by name. A hub of another team also says who sits there. */
export function routeNames(view: ProjectView, team: TeamView) {
  const names = hubNames(view, team)
  for (const group of view.teams) if (group.id !== team.id) for (const hub of group.hubs) {
    const members = hub.members.map(m => m.name).filter(name => name !== hub.name)
    if (members.length) names.set(hub.id, [names.get(hub.id), ...members].join(' · '))
  }
  return names
}

/** The routes that touch this team, or wait for its decision. */
export function teamRoutes(view: ProjectView, team: TeamView) {
  const local = new Set(team.hubs.map(h => h.id))
  return view.graph.connections.filter(c => local.has(c.from) || local.has(c.to) ||
    c.requests.some(r => r.status === 'escalated' && local.has(r.rules?.escalation ?? '')))
}

/** A route in one line: its ends, its type and where it stands. */
function routeWords({ from, to, rules, requests, enabled }: Route, names: Map<string, string>) {
  return {
    ends: (names.get(from) ?? from) + ' → ' + (names.get(to) ?? to),
    purpose: rules?.purpose || t('Connection type unavailable'),
    state: [!enabled && (requests[0] && !requests[0].connection ? t('One-time requests') : t('Disabled')),
      requests.length > 0 && routeStatus(requests)].filter(Boolean).join(' · '),
  }
}

/** The same request can stand in the list and in the inspector: stay where the click was. */
function reveal(from: Element, id: string) {
  const element = [...from.closest('[data-routes]')!.querySelectorAll<HTMLElement>('[data-request]')].find(el => el.dataset.request === id)
  const details = element?.closest('details')
  if (details) details.open = true
  element?.focus()
}

/** The rules of one route, what can be done with it, and every request and round that went by it. */
function RouteBody({ route, routes, view, team, edit, names }: Context & { route: Route; routes: Route[]; names: Map<string, string> }) {
  const { from, to, rules, requests, id, enabled } = route
  const local = team.hubs.some(h => h.id === from)
  return <div className="flex flex-col gap-4 text-12">
    {rules && <RuleDetails rules={rules} names={names} />}
    {enabled && rules && edit && local && view.permission(team.id, 'ops_request').allowed &&
      <Button size="sm" className="self-start" onClick={() => edit({ from, to, requestType: rules.id, route: id })}>{t('Request now')}</Button>}
    {enabled && edit && local && view.permission(team.id, 'ops_graph').allowed &&
      <Button size="sm" className="self-start" onClick={() => edit({ from, to, disconnect: id })}>{t('Disconnect route')}</Button>}
    {requests.map(r => <article key={r.id} data-request={r.id} tabIndex={-1} className="flex flex-col gap-4 break-words mt-8">
      <strong>{r.author === 'operator' ? label('operator') : agentName(view, r.author)} · {requestStatus(r)}{r.round && ' · R' + r.round}</strong>
      <code className="text-11 text-tertiary">{r.id} · {r.work}</code>
      <Revision value={r.revision} />
      {r.why && <p>{r.why}</p>}
      {r.rules && (!rules || r.rules.version !== rules.version) && <>
        <p>{r.rules.purpose} · {t('Version')} {r.rules.version}</p>
        <RuleDetails rules={r.rules} names={names} />
      </>}
      {r.replacement && routes.some(line => line.requests.some(next => next.id === r.replacement)) &&
        <Button variant="link" className="self-start" onClick={event => reveal(event.currentTarget, r.replacement)}>{t('Replacement')} · {r.replacement}</Button>}
      {r.attempts.map(a => <div key={a.id} className="border-l border-border-default pl-8">
        <p>R{a.round} · {agentName(view, a.executor)} · {label(a.status)}{a.outcome && ' · ' + label(a.outcome)}</p>
        <code className="text-11 text-tertiary">{a.id}</code>
        <Revision value={a.revision} />
        <p>{a.evidence}</p>
        {!!a.findings.length && <ul className="m-0 pl-16 list-disc">{a.findings.map((item, index) => <li key={index}>{item}</li>)}</ul>}
        {a.late.map((result, index) => <div key={index} className="text-secondary">
          <Details value={result}>{t('Late result, not credited')} · {label(String(result.outcome))} · {String(result.evidence ?? '')}</Details>
        </div>)}
      </div>)}
      <RequestButtons view={view} request={r} />
    </article>)}
  </div>
}

/** Everything between two places, one part for each route. */
export function PairRoutes({ routes, ...context }: Context & { routes: Route[] }) {
  const names = routeNames(context.view, context.team)
  return <>{routes.map(route => {
    const { ends, purpose, state } = routeWords(route, names)
    return <section key={route.id} className="flex flex-col gap-4 pt-8 border-t border-border-subtle">
      <h4 className="m-0 text-13">{ends} · {purpose}{state && ' · ' + state}</h4>
      <RouteBody {...context} {...{ route, routes, names }} />
    </section>
  })}</>
}

/** Routes as a list: all of them without the graph, and beside it those that leave the team. */
export function Routes({ routes, ...context }: Context & { routes: Route[] }) {
  const { view, team } = context
  const names = routeNames(view, team)
  return <div data-routes className="flex flex-col gap-8 mt-16">
    {routes.map(route => {
      const { ends, purpose, state } = routeWords(route, names)
      return <details key={route.id} className="text-12">
        <summary title={[ends, purpose, state].filter(Boolean).join(' · ')} className="cursor-pointer flex flex-wrap items-center gap-8 break-words">
          <strong>{names.get(route.from) ?? route.from}</strong>
          <span className={'border-b px-16 text-secondary ' + (route.requests.length ? 'border-solid' : 'border-dashed')}>
            {purpose}{state && ' · ' + state}
          </span>
          → <strong>{names.get(route.to) ?? route.to}</strong>
        </summary>
        <div className="p-8"><RouteBody {...context} {...{ route, routes, names }} /></div>
      </details>
    })}
    <Readiness view={view} names={names} local={new Set(team.hubs.map(h => h.id))} />
  </div>
}

export function RuleDetails({ rules, names }: {
  rules: ProjectView['graph']['types'][number]; names: Map<string, string>
}) {
  return <>
    {rules.sender && <p>{t('Sender')} · {rules.sender}</p>}
    {rules.receiver && <p>{t('Receiver')} · {rules.receiver}</p>}
    <p>{t('Trigger')} · {rules.trigger === 'ready' ? t('When ready') : t('Manual')}</p>
    <p>{t('Expected result')} · {rules.result}</p>
    {rules.limit && <p>{t('Round limit')} · {rules.limit}</p>}
    {rules.escalation && <p>{t('Escalate to')} · {names.get(rules.escalation) ?? rules.escalation}</p>}
  </>
}
