import { useQuery } from '@tanstack/react-query'
import { api, qk } from '../../lib/api'
import { label, Revision, withId } from './Display'
import { blankRule, RuleFields, rulesForEdit, rulesForSave, validRule } from './RuleFields'
import { useReview } from './commands'
import { hubNames } from './graphData'
import { useState } from 'react'
import { Modal } from '../../components/Modal'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { GraphReview } from './GraphReview'
import type { ProjectView, TeamView } from './view'

const actions = {
  hub: t('Create hub'), rename: t('Rename hub'), manager: t('Assign manager'),
  join: t('Add participant'), connect: t('Connect'), connection_type: t('Create connection type'), inbound: t('One-time requests'),
  add_project: label('add_project'), remove_project: label('remove_project'),
}
/** What changes the whole team, so it needs no hub. */
const WHOLE = ['hub', 'connection_type', 'add_project', 'remove_project']

function ProjectChoice({ team, add, value, change }: { team: TeamView; add: boolean; value: string; change: (code: string) => void }) {
  const all = useQuery({ queryKey: qk.snapshot(), queryFn: ({ signal }) => api.snapshot(signal), enabled: add })
  const codes = add ? all.data?.projects.map(p => p.code).filter(code => !team.projects.includes(code)) ?? [] : team.projects
  return <>
    <PillGroup wrap label={t('Project')} value={value} onChange={change} options={codes.map(code => [code, code])} />
    {add && all.isError && <p role="alert">{all.error.message}</p>}
    {add && all.isSuccess && !codes.length && <p>{t('The team is already in every project')}</p>}
    <p className="text-12 text-secondary">{t('Members and permissions stay the same. Only those who are in a project get its work.')}</p>
  </>
}
export interface Selection { typeEditor?: boolean; editType?: string; disconnect?: string; requestType?: string; route?: string; from?: string; to?: string }

export function GraphEditor({ view, team, initial, close }: {
  view: ProjectView; team: TeamView; initial: Selection; close: () => void
}) {
  const canEdit = view.permission(team.id, 'ops_graph').allowed
  const [base] = useState(team)
  const [action, choose] = useState(initial.typeEditor ? 'connection_type' : !canEdit || initial.to !== undefined ? 'connect' : initial.from ? 'rename' : 'hub')
  const [from, source] = useState(initial.from ?? '')
  const [target, destination] = useState(initial.to ?? '')
  const [purpose, setPurpose] = useState('work')
  const [name, rename] = useState(base.hubs.find(h => h.id === from)?.name ?? '')
  const [member, assign] = useState('')
  const [intent, setIntent] = useState(canEdit && !initial.requestType ? '' : 'now')
  const [type, setType] = useState(initial.requestType ?? '')
  const [oldType] = useState(() => view.graph.types.find(r => r.id === initial.editType))
  const [rule, setRule] = useState(() => oldType ? rulesForEdit(oldType) : blankRule)
  const [allow, setAllow] = useState('')
  const [assignment, select] = useState('')
  const { edit, review, preview, save, dismiss, back } = useReview(view.project, close)
  const graph = view.graph
  const choices = base.hubs.map(h => [
    h.id, base.hubs.some(other => other.id !== h.id && other.name === h.name) ? withId(h) : h.name, h.id,
  ] as const)
  const jobs = graph.assignments.filter(a => a.from === from)
  const job = jobs.find(a => a.id === assignment)
  const names = hubNames(view, team)
  const otherHubs = [...names].filter(([id]) => !team.hubs.some(h => h.id === id)).map(([id, title]) => [id, title, id] as const)
  const targets = [...choices, ...otherHubs].filter(([id]) => id !== from)
  const newType = action === 'connection_type'
  const projects = action === 'add_project' || action === 'remove_project'
  const connect = action === 'connect'
  const request = connect && intent === 'now'
  /** Moves the open window to the step a refusal asks for, with the chosen hubs kept. */
  const go = (key: string) => { choose(key); setIntent('') }
  const access = view.permission(team.id, request ? 'ops_request' : 'ops_graph')
  const replace = view.permission(from || team.id, 'replace')
  const sameRoute = request && initial.route && initial.from === from && initial.to === target && initial.requestType === type
  const line = graph.connections.find(c => c.enabled && c.from === from && c.to === target &&
    c.rules?.id === type && (!sameRoute || c.id === initial.route))
  // A request goes by a route, or to a hub that takes this type once.
  const direct = !!line || !!view.teams.flatMap(group => group.hubs).find(h => h.id === target)?.inbound.includes(type)
  const unrouted = request && !!target && !!type && !sameRoute && !direct
  const ready = !unrouted && (!sameRoute || !!line) && access.allowed && (initial.disconnect ? true : newType ? validRule(rule) : projects ? !!target : (action === 'hub' || from) && (
    action === 'inbound' ? !!type && !!allow :
    action === 'rename' || action === 'hub' ? !!name.trim()
      : action === 'join' ? !!member
        : action === 'manager' ? !!target
          : target && type && intent && (!request || !!job?.revision)))
  const title = initial.disconnect ? t('Disconnect route') : oldType ? t('Edit connection type') : t('Edit graph')
  function prepare() {
    if (!ready) return
    const address = { from_hub: from, to_hub: target, type_id: type }
    if (request && job) {
      review({ op: 'ops_request', body: {
        trigger: graph.types.find(r => r.id === type)?.trigger,
        work: job.work, assignment: job.id, expected_version: job.version, revision: job.revision,
        ...(line ? { from_hub: from, to_hub: target, connection_id: line.id } : address),
      } })
      return
    }
    const common = { op: action, hub_id: from }
    const change = initial.disconnect ? { op: 'disconnect', connection_id: initial.disconnect }
      : newType ? oldType
        ? { op: action, type_id: oldType.id, expected_version: oldType.version, rules: rulesForSave(rule, null) }
        : { op: action, key: 'type', rules: rulesForSave(rule) }
      : projects ? { op: action, project: target }
      : action === 'inbound' ? { ...common, type_id: type, allow: allow === 'yes' }
      : action === 'hub' ? { op: action, key: 'place', purpose, name: name.trim() }
      : action === 'manager' ? { ...common, manager_id: target === 'none' ? null : target }
        : action === 'rename' ? { ...common, name: name.trim() }
          : action === 'join' ? { ...common, to: member }
            : { op: 'connect', key: 'route', ...address }
    review({ op: 'ops_graph', body: { team_id: base.id, expected_version: base.version, changes: [change] } })
  }
  return <Modal label={title} width="w-[640px]" isolateKeys onClose={dismiss}>
    <div className="flex flex-col gap-12 text-13">
      <h2>{title} · {base.name} · {t('Version')} {base.version}</h2>
      {edit ? <GraphReview edit={edit} view={view} team={team} close={close} save={save} preview={preview} back={back} /> : initial.disconnect ? <>
        <strong>{[initial.from, initial.to].map(id => names.get(id ?? '') ?? id).join(' → ')}</strong>
        <p>{t('No new requests on this route. Those already started finish, and the history stays.')}</p>
        {!access.allowed && <span role="alert">{access.reason || t('Unavailable')}</span>}
        <Button className="self-start" disabled={!ready} variant="primary" onClick={prepare}>{t('Review changes')}</Button>
      </> : <>
        {oldType && <p className="text-12 text-secondary">{t('New requests follow the new rules. Those already started finish under the old ones.')}</p>}
        {canEdit && !oldType && <PillGroup wrap clearable={false} label={t('Action')} value={action}
          options={Object.entries(actions).filter(([key]) => WHOLE.includes(key) || choices.length)}
          onChange={key => {
            choose(key)
            destination('')
            setIntent('')
            rename(key === 'hub' ? '' : base.hubs.find(h => h.id === from)?.name ?? '')
          }} />}
        {newType && <RuleFields team={base} rule={rule} change={setRule} />}
        {projects && <ProjectChoice key={action} team={base} add={action === 'add_project'} value={target} change={destination} />}
        {!WHOLE.includes(action) && <PillGroup wrap clearable={false} label={t('Hub')} value={from} options={choices}
          onChange={id => {
            source(id)
            rename(base.hubs.find(h => h.id === id)?.name ?? '')
            destination('')
            select('')
          }} />}
        {action === 'hub' && <PillGroup label={t('Direction')} value={purpose} onChange={setPurpose} clearable={false}
          options={[[ 'work', t('Work') ], [ 'coordinate', t('Coordination') ]]} />}
        {(action === 'hub' || action === 'rename') &&
          <label className={FIELD_LABEL}>{t('Hub name')} <input className={FIELD} value={name} onChange={e => rename(e.target.value)} /></label>}
        {action === 'join' && <>
          <PillGroup label={t('Agent')} wrap value={member} onChange={assign} options={view.agents.map(a => [a.id, withId(a)])} />
          {replace.reason && <p>{replace.reason}</p>}
        </>}
        {action === 'manager' && <PillGroup label={t('Manager')} wrap value={target} onChange={destination}
          options={[[ 'none', t('No manager') ], ...targets]} />}
        {connect && <PillGroup label={t('Destination')} wrap value={target} onChange={destination} options={targets} />}
        {(connect || action === 'inbound') && <>
          <PillGroup label={t('Purpose')} wrap value={type} onChange={setType} options={graph.types.map(r => [r.id, r.purpose])} />
          {!graph.types.length && <>
            <p>{t('No connection types available')} · {t('Create a connection type first.')}</p>
            {canEdit && <Button className="self-start" onClick={() => go('connection_type')}>{actions.connection_type}</Button>}
          </>}
        </>}
        {action === 'inbound' && <PillGroup label={t('One-time requests')} value={allow} onChange={setAllow}
          options={[[ 'yes', t('Allow') ], [ 'no', t('Block') ]]} />}
        {connect && <>
          <PillGroup label={t('Connection')} disabled={!canEdit} value={intent} onChange={setIntent}
            options={[[ 'route', t('Configure route') ], [ 'now', t('Request now') ]]} />
          {unrouted && <>
            <p role="alert">{t('Set up a route between these hubs first.')}</p>
            {canEdit && <Button className="self-start" onClick={() => setIntent('route')}>{t('Configure route')}</Button>}
          </>}
          {sameRoute && !line && <p role="alert">{t('Unavailable')}</p>}
          {request && <>
            <PillGroup label={t('Work')} wrap value={assignment} onChange={select} options={jobs.map(a => [a.id, a.goal + ' · ' + a.id])} />
            {job?.revision ? <Revision value={job.revision} /> : <p>{!job && jobs.some(a => a.revision) ? t('Select an assignment with a revision') : t('The one who does the work sets its revision when handing it in.')}</p>}
          </>}
        </>}
        {!access.allowed && <span role="alert">{access.reason || t('Unavailable')}</span>}
        <Button className="self-start" disabled={!ready} variant="primary" onClick={prepare}>{t('Review changes')}</Button>
      </>}
      <Button disabled={save.isPending} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}
