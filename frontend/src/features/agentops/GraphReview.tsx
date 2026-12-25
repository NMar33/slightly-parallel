import { eventLabel, known, label, PermissionNames, Stamp, withId } from './Display'
import type { ReactNode } from 'react'
import { Modal } from '../../components/Modal'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { ApiError } from '../../lib/getJson'
import { t, tc } from '../../i18n/scope/aqua'
import { deliveryLabel, type Delivery } from '../../lib/messages'
import { hubNames, roleName } from './graphData'
import { whyText } from './reasons'
import { plain, roleLabel } from './RoleFields'
import type { useReview, useCommand, Result, Edit } from './commands'
import type { ProjectView, TeamView, Values } from './view'

// Revision and connection type inputs both contain only scalar fields.
function includesFields(actual: unknown, requested: unknown) {
  if (!actual || typeof actual !== 'object' || !requested || typeof requested !== 'object') return false
  return Object.entries(requested).every(([field, value]) =>
    ((actual as Record<string, unknown>)[field] ?? null) === (value ?? null))
}

function matches(project: string, edit: Edit, row: NonNullable<Result['changes']>[number]) {
  const after = row.after
  if (edit.op === 'ops_config') return row.type === 'ProjectSettings' && after.project === project
  if (edit.op === 'ops_access') {
    const card = edit.body.catalog as Values | undefined
    if (card) return row.type === 'Role' && (!card.role_id || card.role_id === row.id) && row.reason !== 'original'
    if (edit.body.revoke_id) return row.type === 'Grant' && row.id === edit.body.revoke_id
    return after.agent_id === edit.body.to && (edit.body.grant ? row.type === 'Grant'
      : row.type === 'AgentRole' && (!edit.body.role_id || after.role_id === edit.body.role_id))
  }
  if (edit.op === 'ops_graph' && edit.body.model_defaults) return row.type === 'Team' && row.id === edit.body.team_id
  if (edit.op === 'ops_work' && edit.body.action === 'create') return row.type === 'Assignment' &&
    row.reason === 'assigned' && after.participation_id === edit.body.participation_id && after.start === edit.body.start
  if (edit.op === 'ops_work' && edit.body.action === 'cancel') return row.type === 'Assignment' &&
    row.id === edit.body.assignment && after.status === 'cancelled'
  if (edit.op === 'ops_work' && edit.body.action === 'go') return row.type === 'Assignment' && row.id === edit.body.assignment && !!after.go_at
  if (edit.op === 'ops_work') return row.type === 'Request' && row.id === edit.body.request &&
    row.reason === 'decision' && after.status === 'completed' && after.reason === 'Decision: ' + edit.body.reason
  if (edit.op === 'ops_request') {
    if (edit.body.action === 'replace') return row.type === 'Request' && row.reason === 'replacement' &&
      after.assignment_id === edit.body.assignment && includesFields(after.revision, edit.body.revision)
    if (edit.body.action === 'cancel') return row.type === 'Request' && row.id === edit.body.request && after.status === 'cancelled'
    if (edit.body.action === 'handover') return row.type === 'Request' && row.id === edit.body.request && row.reason === 'transfer'
    return row.type === 'Request' && after.work_id === edit.body.work && after.assignment_id === edit.body.assignment
      && after.from_hub === edit.body.from_hub && after.to_hub === edit.body.to_hub
      && includesFields(after.revision, edit.body.revision)
      && (after.connection_id ?? null) === (edit.body.connection_id ?? null)
      && (!edit.body.type_id || includesFields(after.rules, { id: edit.body.type_id }))
  }
  const [change] = edit.body.changes as Record<string, unknown>[]
  switch (change.op) {
    case 'hub': return row.type === 'Hub' && after.team_id === edit.body.team_id && after.name === change.name && after.purpose === change.purpose
    case 'add_project': case 'remove_project': return row.type === 'Team' && row.id === edit.body.team_id && row.reason === change.op
      && Array.isArray(after.projects) && after.projects.includes(change.project) === (change.op === 'add_project')
    case 'manager': return row.id === change.hub_id && after.manager_id === change.manager_id
    case 'rename': return row.id === change.hub_id && after.name === change.name
    case 'join': return row.type === 'Participation' && after.hub_id === change.hub_id && after.agent_id === change.to
    case 'availability': return row.type === 'Participation' && row.id === change.participation_id && after.availability === change.availability
    case 'connect': return row.type === 'Connection' && after.from_hub === change.from_hub &&
      after.to_hub === change.to_hub && after.type_id === change.type_id
    case 'connection_type': return row.type === 'ConnectionType' && (!change.type_id || row.id === change.type_id) && includesFields(after, change.rules)
    case 'subscribe': return row.type === 'Subscription' && includesFields(after.recipient, change.recipient) && String(after.events) === String(change.events)
    case 'unsubscribe': return row.type === 'Subscription' && row.id === change.subscription_id && after.enabled === false
    case 'disconnect': return row.type === 'Connection' && row.id === change.connection_id && after.enabled === false
    case 'inbound': return row.id === change.hub_id && Array.isArray(after.inbound) &&
      after.inbound.includes(change.type_id) === change.allow
    default: return false
  }
}

const labels: Record<string, string> = {
  scan_interval_minutes: label('scan_interval_minutes'), escalation_minutes: label('escalation_minutes'),
  registry: 'Registry', base: t('Base revision'), branch_template: t('Branch template'), path_template: t('Folder template'), create_roots: t('Creation roots'), scan_roots: t('Scan roots'),
  model_defaults: t('Default model'), tiers: t('Tiers'), fields: t('Role fields'),
  actions: t('Actions'), scope: t('Scope'), issuer: t('Granted by'), expires_at: t('Expires'),
  role_id: t('Role'), role_version: t('Version'), overrides: t('Individual values'), parent_id: t('Parent grant'),
  revoked_at: t('Revoked'), project: t('Project'), projects: t('Projects'), delegable: t('Delegable actions'),
  team_id: t('Team'), hub_id: t('Hub'), manager_id: t('Manager'), agent_id: t('Agent'),
  name: t('Name'), purpose: t('Purpose'), from_hub: t('Sender'), to_hub: t('Receiver'),
  type_id: t('Connection type'), trigger: t('Trigger'), sender_instruction: t('Sender instruction'),
  receiver_instruction: t('Receiver instruction'), expected_result: t('Expected result'),
  max_rounds: t('Round limit'), escalation_hub_id: t('Escalate to'), revision: t('Revision'),
  executor: t('Executor'), status: t('Status'), availability: t('Status'),
  goal: t('What to do'), start: tc('ops', 'Start'), go_at: label('go_at'), round: t('Round'), reason: t('Reason'),
  assignment_id: t('Assignment'), connection_id: t('Route'), request_id: t('Request'),
  work_id: t('Work'), author: t('Sender'), rules: t('Rules'), inbound: t('One-time requests'),
  delivery: t('Delivery'), recipient: t('Recipient'), events: t('Events'), limits: t('Limits'), answer_classes: t('Answer types'), team_ids: t('Teams'), role_ids: t('Roles'), models: t('Models'),
}
const nameOf = (key: string) => labels[key] ?? roleLabel(key)
/** Codes that mean something else under another field. */
const words: Record<string, Record<string, string>> = {
  purpose: { work: t('Work'), coordinate: t('Coordination') }, trigger: { manual: t('Manual'), ready: t('When ready') },
}
/** The event in words. The last change of a graph edit starts with its name and goes on with the IDs it touched. */
function eventName(type: string, reason: string) {
  const [first] = reason.split(' ')
  return known('change_' + type + '_' + first) ?? known('change_' + reason) ?? known('change_' + first) ?? reason
}
/** What a version conflict names: a field, or «event Type id» for each record of a graph edit. */
const changedText = (what: string) => what.split(', ').map(part => {
  const [, reason, type, id] = /^(.+) ([A-Z]\w+) (\S+)$/.exec(part) ?? []
  return type ? [known('kind_' + type) ?? type, eventName(type, reason!), id].join(' · ') : known('change_' + part) ?? nameOf(part)
}).join(' · ')
/** One edit can touch a record twice. Its last version already holds both steps.
 *  A request is handed out in the same edit: it stays once, named by what the operator did to it. */
const settled = (changes: NonNullable<Result['changes']>) => changes.filter((row, i) => !changes.slice(i + 1).some(next =>
  next.type === row.type && next.id === row.id &&
  (row.type === 'Request' || eventName(next.type, next.reason) === eventName(row.type, row.reason)))).map(row => {
  const first = row.type === 'Request' && changes.find(other => other.type === row.type && other.id === row.id)
  return first && first.reason !== 'submitted' ? { ...row, reason: first.reason } : row
})
const empty = (value: unknown) => value == null || (typeof value === 'object' && !Object.keys(value).length)

/** Any value of a record in words: IDs with their names, a scope or a set of rules by its fields. */
export function wordsOf(view: ProjectView) {
  const names = new Map([...[...view.agents, ...view.teams].map(item => [item.id, item.name] as const), ...hubNames(view)])
  for (const rule of view.graph.types) names.set(rule.id, rule.purpose)
  for (const job of view.graph.assignments) names.set(job.work, job.goal)
  function display(value: unknown, key = ''): string {
    if (Array.isArray(value)) return value.map(item => display(item, key)).join(', ') || '—'
    if (key === 'recipient') return display((value as Values).id)
    if (key === 'role_id' || key === 'role_ids') return roleName(view, value) ?? String(value ?? '—')
    if (key === 'delivery') return deliveryLabel(value as Delivery)
    if (key === 'events') return eventLabel(String(value))
    if (value && typeof value === 'object') {
      return Object.entries(value).filter(([, v]) => !empty(v))
        .map(([field, v]) => [nameOf(field), display(v, field)].join(' · ')).join(' / ') || '—'
    }
    if (typeof value === 'boolean') return plain(value)
    const word = words[key]?.[String(value)] ?? (value === 'operator' ? label('operator') : undefined)
    if (word) return word
    const name = names.get(String(value))
    return name ? withId({ id: String(value), name }) : String(value ?? '—')
  }
  return { names, display }
}

export function Affected({ changes, view }: { changes: NonNullable<Result['changes']>; view: ProjectView }) {
  const { names, display } = wordsOf(view)
  return <ul className="flex flex-col gap-8">
    {settled(changes).map(({ type, id, reason, version, after }) =>
      <li key={JSON.stringify([type, id, version])}>
        <strong>{String(after.name ?? names.get(id) ?? known('kind_' + type) ?? type)}</strong> · {eventName(type, reason)}
        <code className="text-11 text-tertiary"> {id} · {t('Version')} {version}</code>
        <dl className="grid grid-cols-[auto_1fr] gap-x-8 text-12">
          {Object.entries(after).filter(([key, value]) => labels[key] &&
            (key !== 'model_defaults' || !empty(value))).map(([key, value]) =>
            <div className="contents" key={key}>
              <dt className="text-secondary">{labels[key]}</dt>
              <dd className="break-words">{key === 'go_at' && value ? <Stamp at={String(value)} /> : key === 'expires_at' ? value
                ? <Stamp at={String(value)} />
                : t('Until revoked') : key === 'reason' && value ? whyText(after) : ['status', 'availability', 'start'].includes(key) ? label(String(value)) :
                  (key === 'actions' || key === 'delegable') && Array.isArray(value)
                    ? <PermissionNames actions={value} /> : display(value, key)}</dd>
            </div>)}
        </dl>
      </li>)}
  </ul>
}

export function GraphReview({ edit, team, view, close, back, preview, save }: {
  preview: ReturnType<typeof useCommand>
  save: ReturnType<typeof useCommand>
  edit: Edit; team?: TeamView; view: ProjectView; close: () => void; back: () => void
}) {
  const access = edit.op === 'ops_access' && !edit.body.catalog && !view.permission('project', 'preview_access').allowed
    ? view.permission('project', 'preview_access')
    : edit.body.request && edit.body.action ? view.permission(String(edit.body.request), String(edit.body.action))
    : edit.body.catalog ? view.permission('project', 'catalog')
    : edit.op === 'ops_work' && edit.body.assignment ? view.permission(String(edit.body.assignment), String(edit.body.action))
    : view.permission(String(edit.body.to ?? team?.id ?? 'project'), edit.op)
  const changes = preview.data?.preview === true && preview.data.changes?.some(row => matches(view.project, edit, row))
    ? preview.data.changes : undefined
  const before = view.agents.find(a => a.id === edit.body.to)?.effective
  const after = preview.data?.effective
  const grant = edit.body.grant as Values | undefined
  const saved = save.data?.grant_id
  if (saved) {
    const actual = view.agents.find(a => a.id === edit.body.to)?.grants.find(g => g.id === saved)
    return <p role="status">{t('Saved')} · {saved} · {actual
      ? actual.expires ? <Stamp at={actual.expires} /> : t('Until revoked')
      : t('Refreshing')}</p>
  }
  const failure = preview.error ?? save.error
  const body = failure instanceof ApiError ? failure.body as {
    code?: string; changed?: string[]; version?: number
  } | null : null
  const conflict = body?.code === 'version_conflict'
  const pending = preview.isPending || save.isPending
  return <>
    {preview.isPending && <p role="status">{t('Checking changes')}</p>}
    {!access.allowed && <span role="alert">{access.reason ?? t('Unavailable')}</span>}
    {failure && <div role="alert">{preview.refusal ?? save.refusal}
      {conflict && <p>{t('Version')} {body.version} · {body.changed?.map(changedText).join(' · ')}</p>}
    </div>}
    {preview.isSuccess && !changes?.length && <span role="alert">{t('No changes to confirm')}</span>}
    {changes?.length ? <>
      <h3>{t('Affected parties and rules')}</h3>
      {grant?.duration_seconds != null && <p>{t('Estimated expiry. The duration starts at confirmation.')}</p>}
      <Affected changes={changes} view={view} />
      {after && (edit.body.role_id || edit.body.overrides) != null && Object.keys({ ...before, ...after }).map(key =>
        <p key={key}>{nameOf(key)} · {plain(before?.[key])} → {plain(after[key])}
          {Object.hasOwn(after, key) && ' · ' + (preview.data?.sources?.[key] === 'agent' ? t('Individual') : t('Template'))}</p>)}
      {preview.data?.dependent_ids && <p>{t('Dependent grants')} · {preview.data.dependent_ids.join(', ') || '—'}</p>}
      {preview.data?.objects?.filter(o => o.type === 'ConnectionType').map(rule =>
        <div key={String(rule.id)} className="text-12">
          <strong>{String(rule.purpose)}</strong>
          <p>{t('Sender')} · {String(rule.sender_instruction)}</p>
          <p>{t('Receiver')} · {String(rule.receiver_instruction)}</p>
          <p>{t('Expected result')} · {String(rule.expected_result)}</p>
          <p>{t('Trigger')} · {words.trigger![String(rule.trigger)] ?? String(rule.trigger)}</p>
          {rule.max_rounds != null && <p>{t('Round limit')} · {String(rule.max_rounds)}</p>}
          {rule.escalation_hub_id != null && <p>{t('Escalate to')} · {String(rule.escalation_hub_id)}</p>}
        </div>)}
      {save.isPending && <p role="status">{t('Saving')}</p>}
      {!conflict && access.allowed && !save.isPending && <Confirm cancelLabel={t('Cancel')} action={edit.body.revoke_id ? t('Revoke') : edit.op === 'ops_request' && (!edit.body.action || edit.body.action === 'resubmit') ? t('Send request') : t('Save changes')}
        text={t('Confirm the changes shown above')} busy={pending}
        onYes={() => save.mutate(edit, { onSuccess: result => { if (!result.grant_id) close() } })} onNo={save.isError ? close : back} />}
    </> : <div className="flex gap-8">
      <Button variant="primary" disabled={pending || !access.allowed || conflict}
        onClick={() => preview.mutate({ op: edit.op, body: { ...edit.body, preview: true } })}>{t('Preview')}</Button>
      <Button disabled={pending} onClick={back}>{t('Back')}</Button>
    </div>}
  </>
}

export function ReviewModal({ label, heading, view, team, state, close, children, confirmation }: {
  label: string; heading: ReactNode; view: ProjectView; team?: TeamView
  state: ReturnType<typeof useReview>; close: () => void; children: ReactNode; confirmation?: ReactNode
}) {
  const { edit, preview, save, back, dismiss } = state
  return <Modal label={label} onClose={dismiss} width="w-[760px]" isolateKeys>
    <div className="flex flex-col gap-12 text-13">
      {heading}
      {edit ? confirmation ?? <GraphReview {...{ view, team, edit, preview, save, back, close }} /> : children}
      <Button disabled={save.isPending} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}
