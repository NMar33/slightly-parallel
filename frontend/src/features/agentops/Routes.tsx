import { useRouteLines, RouteLines, laneHeight } from './RouteLines'
import { label, Revision, Details } from './Display'
import { useRef } from 'react'
import { Button } from '../../components/primitives/Button'
import { Readiness, requestStatus, routeStatus } from './Activity'
import type { Selection } from './GraphEditor'
import { hubNames, agentName } from './graphData'
import { RequestButtons } from './RequestAction'
import { t } from '../../i18n/scope/aqua'
import type { ProjectView, TeamView } from './view'

export function Routes({ view, team, edit, activity, graph }: { graph?: boolean; activity?: boolean; view: ProjectView; team: TeamView; edit?: (s: Selection) => void }) {
  const anchors = useRef(new Map<string, HTMLElement>())
  function reveal(id: string) {
    const element = anchors.current.get(id)
    const details = element?.closest('details')
    if (details) details.open = true
    element?.focus()
  }
  const local = new Set(team.hubs.map(h => h.id))
  const names = hubNames(view, team)
  if (activity) for (const group of view.teams) for (const hub of group.hubs) {
    if (local.has(hub.id)) continue
    const members = hub.members.map(m => m.name).filter(name => name !== hub.name)
    if (members.length) names.set(hub.id, [names.get(hub.id), ...members].join(' · '))
  }
  const lines = view.graph.connections.filter(c => local.has(c.from) || local.has(c.to) ||
    c.requests.some(r => r.status === 'escalated' && local.has(r.rules?.escalation ?? '')))

  const { paths, lanes } = useRouteLines(lines, !!graph, team.hubs)

  return <div ref={lanes} className="relative flex flex-col gap-8 mt-16" style={{ paddingTop: paths.size * laneHeight }}>
    {paths.size > 0 && <RouteLines paths={paths} />}
    {lines.map(({ from, to, rules, requests, id, enabled }) => {
      const point = paths.get(id)
      const ends = (names.get(from) ?? from) + ' → ' + (names.get(to) ?? to)
      const purpose = rules?.purpose || t('Connection type unavailable')
      const state = [!enabled && (requests[0] && !requests[0].connection ? t('One-time requests') : t('Disabled')),
        activity && requests.length > 0 && routeStatus(requests)].filter(Boolean).join(' · ')
      return <details key={id} className="text-12">
        <summary title={[ends, purpose, state].filter(Boolean).join(' · ')}
          style={point ? { left: 'clamp(120px, ' + point.left + 'px, 100% - 120px)', top: point.top } : undefined}
          className={'cursor-pointer flex items-center gap-8 break-words ' + (point
            ? 'absolute -translate-x-1/2 -translate-y-1/2 bg-base px-8 max-w-[240px] rounded-input border border-border-default'
            : 'flex-wrap')}>
          {point ? <span className="min-w-0 py-4 text-center">
            <strong className="block truncate">{ends}</strong>
            <span className="flex gap-4"><span className="truncate">{purpose}</span>
              {state && <span className="shrink-0 max-w-[164px] truncate">{state}</span>}
            </span>
          </span> : <>
            <strong>{names.get(from) ?? from}</strong>
            <span className={'border-b px-16 text-secondary ' + (requests.length ? 'border-solid' : 'border-dashed')}>
              {purpose}{state && ' · ' + state}
            </span>
            → <strong>{names.get(to) ?? to}</strong>
          </>}
        </summary>
        <div className="flex flex-col gap-4 p-8">
          {point && <strong>{ends} · {purpose}{state && ' · ' + state}</strong>}
          {rules && <RuleDetails rules={rules} names={names} />}
          {enabled && rules && edit && local.has(from) && view.permission(team.id, 'ops_request').allowed &&
            <Button size="sm" className="self-start" onClick={() => edit({ from, to, requestType: rules.id, route: id })}>{t('Request now')}</Button>}
          {enabled && edit && local.has(from) && view.permission(team.id, 'ops_graph').allowed &&
            <Button size="sm" className="self-start" onClick={() => edit({ from, to, disconnect: id })}>{t('Disconnect route')}</Button>}
          {requests.map(r => <article key={r.id} tabIndex={-1} className="flex flex-col gap-4 break-words mt-8"
            ref={element => { if (element) anchors.current.set(r.id, element); else anchors.current.delete(r.id) }}>
            <strong>{r.author === 'operator' ? label('operator') : agentName(view, r.author)} · {requestStatus(r)}{r.round && ' · R' + r.round}</strong>
            <code className="text-11 text-tertiary">{r.id} · {r.work}</code><Revision value={r.revision} />
            {r.why && <p>{r.why}</p>}
            {r.rules && (!rules || r.rules.version !== rules.version) && <>
              <p>{r.rules.purpose} · {t('Version')} {r.rules.version}</p>
              <RuleDetails rules={r.rules} names={names} />
            </>}
            {r.replacement && lines.some(line => line.requests.some(next => next.id === r.replacement)) &&
              <Button variant="link" className="self-start" onClick={() => reveal(r.replacement)}>{t('Replacement')} · {r.replacement}</Button>}
            {r.attempts.map(a => <div key={a.id} className="border-l border-border-default pl-8">
              <p>R{a.round} · {agentName(view, a.executor)} · {label(a.status)}{a.outcome && ' · ' + label(a.outcome)}</p>
              <code className="text-11 text-tertiary">{a.id}</code>
              <Revision value={a.revision} />
              <p>{a.evidence}</p>
              {a.findings.map((item, index) => <p key={index}>{item}</p>)}
              {a.late.map((result, index) => <div key={index} className="text-secondary">
                <Details value={result}>{t('Late result, not credited')} · {label(String(result.outcome))} · {String(result.evidence ?? '')}</Details>
              </div>)}
            </div>)}
            <RequestButtons view={view} request={r} />
          </article>)}
        </div>
      </details>
    })}
    <Readiness view={view} names={names} local={local} />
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
