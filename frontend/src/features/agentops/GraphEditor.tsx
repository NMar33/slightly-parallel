import { Revision } from './Display'
import { blankRule, RuleFields, rulesForSave, validRule } from './RuleFields'
import { useReview } from './commands'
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
}
export interface Selection { typeEditor?: boolean; requestType?: string; route?: string; from?: string; to?: string }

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
  const [rule, setRule] = useState(blankRule)
  const [allow, setAllow] = useState('')
  const [assignment, select] = useState('')
  const { edit, review, preview, save, dismiss, back } = useReview(view.project, close)
  const graph = view.graph
  const choices = base.hubs.map(h => [
    h.id, base.hubs.some(other => other.id !== h.id && other.name === h.name) ? h.name + ' · ' + h.id : h.name, h.id,
  ] as const)
  const jobs = graph.assignments.filter(a => a.from === from)
  const job = jobs.find(a => a.id === assignment)
  const otherHubs = view.teams.filter(t => t.id !== team.id).flatMap(t =>
    t.hubs.map(h => [h.id, t.name + ' · ' + h.name, h.id] as const))
  const targets = [...choices, ...otherHubs].filter(([id]) => id !== from)
  const newType = action === 'connection_type'
  const connect = action === 'connect'
  const request = connect && intent === 'now'
  const access = view.permission(team.id, request ? 'ops_request' : 'ops_graph')
  const replace = view.permission(from || team.id, 'replace')
  const sameRoute = request && initial.route && initial.from === from && initial.to === target && initial.requestType === type
  const line = graph.connections.find(c => c.enabled && c.from === from && c.to === target &&
    c.rules?.id === type && (!sameRoute || c.id === initial.route))
  const ready = (!sameRoute || !!line) && access.allowed && (newType ? validRule(rule) : (action === 'hub' || from) && (
    action === 'inbound' ? !!type && !!allow :
    action === 'rename' || action === 'hub' ? !!name.trim()
      : action === 'join' ? !!member
        : action === 'manager' ? !!target
          : target && type && intent && (!request || !!job?.revision)))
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
    const change = newType ? { op: action, key: 'type', rules: rulesForSave(rule) }
      : action === 'inbound' ? { ...common, type_id: type, allow: allow === 'yes' }
      : action === 'hub' ? { op: action, key: 'place', purpose, name: name.trim() }
      : action === 'manager' ? { ...common, manager_id: target === 'none' ? null : target }
        : action === 'rename' ? { ...common, name: name.trim() }
          : action === 'join' ? { ...common, to: member }
            : { op: 'connect', key: 'route', ...address }
    review({ op: 'ops_graph', body: { team_id: base.id, expected_version: base.version, changes: [change] } })
  }
  return <Modal label={t('Edit graph')} width="w-[640px]" isolateKeys onClose={dismiss}>
    <div className="flex flex-col gap-12 text-13">
      <h2>{t('Edit graph')} · {base.name} · {t('Version')} {base.version}</h2>
      {edit ? <GraphReview edit={edit} view={view} team={team} close={close} save={save} preview={preview} back={back} /> : <>
        {canEdit && <PillGroup wrap clearable={false} label={t('Action')} value={action}
          options={Object.entries(actions).filter(([key]) => key === 'hub' || key === 'connection_type' || choices.length)}
          onChange={key => {
            choose(key)
            destination('')
            setIntent('')
            rename(key === 'hub' ? '' : base.hubs.find(h => h.id === from)?.name ?? '')
          }} />}
        {newType && <RuleFields team={base} rule={rule} change={setRule} />}
        {action !== 'hub' && !newType && <PillGroup wrap clearable={false} label={t('Hub')} value={from} options={choices}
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
          <PillGroup label={t('Agent')} wrap value={member} onChange={assign} options={view.agents.map(a => [a.id, a.name + ' · ' + a.id])} />
          {replace.reason && <p>{replace.reason}</p>}
        </>}
        {action === 'manager' && <PillGroup label={t('Manager')} wrap value={target} onChange={destination}
          options={[[ 'none', t('No manager') ], ...targets]} />}
        {connect && <PillGroup label={t('Destination')} wrap value={target} onChange={destination} options={targets} />}
        {(connect || action === 'inbound') && <>
          <PillGroup label={t('Purpose')} wrap value={type} onChange={setType} options={graph.types.map(r => [r.id, r.purpose])} />
          {!graph.types.length && <p>{t('No connection types available')}</p>}
        </>}
        {action === 'inbound' && <PillGroup label={t('One-time requests')} value={allow} onChange={setAllow}
          options={[[ 'yes', t('Allow') ], [ 'no', t('Block') ]]} />}
        {connect && <>
          <PillGroup label={t('Connection')} disabled={!canEdit} value={intent} onChange={setIntent}
            options={[[ 'route', t('Configure route') ], [ 'now', t('Request now') ]]} />
          {sameRoute && !line && <p role="alert">{t('Unavailable')}</p>}
          {request && <>
            <PillGroup label={t('Work')} wrap value={assignment} onChange={select} options={jobs.map(a => [a.id, a.goal + ' · ' + a.id])} />
            {job?.revision ? <Revision value={job.revision} /> : <p>{t('Select an assignment with a revision')}</p>}
          </>}
        </>}
        {!access.allowed && <span role="alert">{access.reason || t('Unavailable')}</span>}
        <Button className="self-start" disabled={!ready} variant="primary" onClick={prepare}>{t('Review changes')}</Button>
      </>}
      <Button disabled={save.isPending} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}
