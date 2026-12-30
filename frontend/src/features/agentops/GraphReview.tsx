import { eventLabel, known, label, PermissionNames, Stamp, withId } from './Display'
import type { ReactNode } from 'react'
import { Modal } from '../../components/Modal'
import { Button } from '../../components/primitives/Button'
import { ApiError } from '../../lib/getJson'
import { t, tc } from '../../i18n/scope/aqua'
import { deliveryLabel, type Delivery } from '../../lib/messages'
import { hubNames, roleName } from './graphData'
import { whyText } from './reasons'
import { plain, roleLabel } from './RoleFields'
import type { useReview, useCommand, Result } from './commands'
import type { ProjectView, Values } from './view'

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

export function CommandError({ command }: { command: ReturnType<typeof useCommand> }) {
  if (!command.error) return null
  const body = command.error instanceof ApiError ? command.error.body as {
    code?: string; changed?: string[]; version?: number
  } | null : null
  const conflict = body?.code === 'version_conflict'
  const changed = body?.changed?.map(changedText).join(' · ')
  const conflictDetails = conflict && (body?.version != null || changed)
    ? [body?.version != null ? `${t('Version')} ${body.version}` : '', changed].filter(Boolean).join(' · ') : ''
  return <div role="alert">
    {command.refusal}
    {conflictDetails && <p>{conflictDetails}</p>}
  </div>
}

export function ActionModal({ label, heading, busy, close, width = 'w-[760px]', children }: {
  label: string; heading: ReactNode; busy?: boolean; close: () => void; width?: string; children: ReactNode
}) {
  const dismiss = () => { if (!busy) close() }
  return <Modal label={label} onClose={dismiss} width={width} isolateKeys>
    <div className="flex flex-col gap-12 text-13">
      {heading}
      {children}
      <Button disabled={busy} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}

export function ReviewModal({ label, heading, state, children, confirmation }: {
  label: string; heading: ReactNode
  state: ReturnType<typeof useReview>; children: ReactNode; confirmation?: ReactNode
}) {
  const { edit, save, dismiss } = state
  return <Modal label={label} onClose={dismiss} width="w-[760px]" isolateKeys>
    <div className="flex flex-col gap-12 text-13">
      {heading}
      {edit ? confirmation : children}
      <Button disabled={save.isPending} onClick={dismiss}>{t('Close')}</Button>
    </div>
  </Modal>
}
