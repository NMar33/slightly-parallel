import type { ReactNode } from 'react'
import { t, tc } from '../../i18n/scope/aqua'
import { dayMonthIn, hoursMinutes } from '../../lib/zoneTime'
import { agentLabel } from '../../utils/agentLabel'
import { relativeTime } from '../../utils/dateUtils'
import type { Option, TeamFacts, Values } from './view'

const labels = new Map([
  ['connected', tc('ops', 'connected')],
  ['started', tc('ops', 'started')],
  ['branch', t('Branch')],
  ['directory', t('Directory')],
  ['environment', t('Environment')],
  ['registry_register', t('Register environment')],
  ['registry_register_candidate', t('Register')],
  ['registry_use', t('Use environment')],
  ['registry_stop_use', t('Stop using')],
  ['registry_transfer', t('Transfer responsibility')],
  ['registry_extend', t('Change expiry')],
  ['registry_release', t('Release resource')],
  ['candidate', t('Candidate')],
  ['resource_review', t('Needs review')],
  ['released', t('Released')],
  ['missing', t('Resource missing')],
  ['not_run', t('No scan performed')],
  ['ok', t('Scan completed')],
  ['partial', t('Partial scan')],
  ['error', t('Scan failed')],
  ['names', t('Name by the template')],
  ['scan_interval_minutes', t('Scan interval (minutes)')],
  ['escalation_minutes', t('Escalation delay (minutes)')],
  ['waiting', tc('ops', 'waiting')],
  ['available', tc('ops', 'available')],
  ['unavailable', tc('ops', 'unavailable')],
  ['busy', tc('ops', 'busy')],
  ['exhausted', tc('ops', 'exhausted')],
  ['new', 'New'], ['fork', 'Fork'], ['inherit', 'Inherit'],
  ['inherit_inherited', t('Memory inherited')],
  ['inherit_empty', t('Nothing to pass on')],
  ['inherit_denied', t('Memory not passed on')],
  ['inherit_unknown', t('Memory transfer unconfirmed')],
  ['go', t('Start now')],
  ['wait', t('Wait')],
  ['go_at', t('Start allowed')],
  ['add_project', t('Add to project')],
  ['remove_project', t('Remove from project')],
  ['change_created', tc('change', 'created')],
  ['change_updated', tc('change', 'updated')],
  ['change_joined', tc('change', 'participant added')],
  ['change_renamed', tc('change', 'renamed')],
  ['change_manager', tc('change', 'manager changed')],
  ['change_connected', tc('change', 'connected')],
  ['change_disconnected', tc('change', 'disconnected')],
  ['change_configured', tc('change', 'configured')],
  ['change_rules', tc('change', 'rules changed')],
  ['change_inbound', tc('change', 'one-time requests changed')],
  ['change_granted', tc('change', 'permissions granted')],
  ['change_revoked', tc('change', 'permissions revoked')],
  ['change_role_assigned', tc('change', 'role assigned')],
  ['change_imported', tc('change', 'role assigned')],
  ['change_role_changed', tc('change', 'role changed')],
  ['change_catalog', tc('change', 'catalog changed')],
  ['change_assigned', tc('change', 'assigned')],
  ['change_replaced', tc('change', 'replaced')],
  ['change_replacement', tc('change', 'new participant')],
  ['change_Request_replacement', tc('change', 'replaced')],
  ['change_workspace', tc('change', 'workspace handed over')],
  ['change_availability', tc('change', 'availability changed')],
  ['change_handover', tc('change', 'handed over')],
  ['change_transfer', tc('change', 'transferred')],
  ['change_transferred', tc('change', 'transferred')],
  ['change_submitted', tc('change', 'created')],
  ['change_work', tc('change', 'created')],
  ['change_reserved', tc('ops', 'reserved')],
  ['change_Assignment_stopped', tc('change', 'cancelled')],
  ['change_Work_cancel', tc('change', 'cancelled')],
  ['change_Request_archive', tc('change', 'cancelled')],
  ['change_Connection_archive', tc('change', 'disconnected')],
  ['change_Subscription_archive', tc('change', 'unsubscribed')],
  ['change_Team_pause', t('Pause')],
  ['change_Team_resume', t('Resume team')],
  ['change_Team_archive', t('Archive team')],
  ['change_Team_add_project', t('Add to project')],
  ['change_Team_remove_project', t('Remove from project')],
  ['change_queued', tc('change', 'queued')],
  ['change_go', tc('change', 'start allowed')],
  ['change_cancelled', tc('change', 'cancelled')],
  ['change_withdrawn', tc('change', 'withdrawn')],
  ['change_decision', tc('change', 'decision recorded')],
  ['change_result', tc('change', 'result recorded')],
  ['change_participation ended', tc('change', 'participation ended')],
  ['change_subscribed', tc('change', 'subscribed')],
  ['change_unsubscribed', tc('change', 'unsubscribed')],
  ['kind_Subscription', t('Subscription')],
  ['event_completed', t('Review completed')],
  ['event_checks_passed', t('All required checks passed')],
  ['event_escalated', t('Coordinator decision required')],
  ['kind_Team', t('Team')],
  ['kind_Hub', t('Hub')],
  ['kind_Participation', t('Participant')],
  ['kind_Connection', t('Route')],
  ['kind_ConnectionType', t('Connection type')],
  ['kind_Assignment', t('Assignment')],
  ['kind_Request', t('Request')],
  ['kind_Attempt', t('Attempt')],
  ['kind_Work', t('Work')],
  ['kind_Grant', t('Permissions')],
  ['kind_Role', t('Role')],
  ['kind_AgentRole', t('Role')],
  ['kind_ProjectSettings', t('Project settings')],
  ['launch_retry', t('Retry')],
  ['launch_reconcile', t('Check launch')],
  ['availability_on', t('Accept requests')],
  ['availability_off', t('Stop accepting')],
  ['assigned', tc('ops', 'assigned')],
  ['queued', tc('ops', 'queued')],
  ['closed', tc('ops', 'closed')],
  ['changes', tc('ops', 'changes')],
  ['ready', tc('ops', 'ready')],
  ['failed', tc('ops', 'failed')],
  ['delivered', tc('ops', 'delivered')],
  ['occupied', tc('ops', 'occupied')],
  ['pending', tc('ops', 'pending')],
  ['completed', tc('ops', 'completed')],
  ['accepted', tc('ops', 'accepted')],
  ['sent', tc('ops', 'sent')],
  ['reserved', tc('ops', 'reserved')],
  ['planned', tc('ops', 'planned')],
  ['preparing', tc('ops', 'preparing')],
  ['starting', tc('ops', 'starting')],
  ['withdrawn', tc('ops', 'withdrawn')],
  ['transferred', tc('ops', 'transferred')],
  ['participant_replaced', tc('participant', 'replaced')],
  ['replaced', tc('ops', 'replaced')],
  ['cancelled', tc('ops', 'cancelled')],
  ['archived', tc('ops', 'archived')],
  ['paused', tc('ops', 'paused')],
  ['active', tc('ops', 'active')],
  ['unknown', tc('ops', 'unknown')],
  ['cli', tc('ops', 'cli')],
  ['agent', tc('ops', 'agent')],
  ['declared', t('Declared')],
  ['observed', t('Observed by CLI')],
  ['parent', t('Confirmed by parent')],
  ['timer', tc('ops', 'timer')],
  ['server', tc('ops', 'server')],
  ['workspace_project', t('Shared project directory')],
  ['workspace_worktree', t('Own copy')],
  ['workspace_directory', t('Own folder')],
  ['workspace_existing', t('Ready workspace')],
  ['reader', tc('access', 'Read')],
  ['writer', tc('access', 'Write')],
  ['workspace', tc('ops', 'workspace')],
  ['worktree', tc('ops', 'worktree')],
  ['checkout', tc('ops', 'worktree')],
  ['participation', t('Participant')],
  ['brief', t('Brief')],
  ['delivery', tc('ops', 'delivery')],
  ['identity', tc('ops', 'identity')],
  ['session', tc('ops', 'session')],
  ['launch', tc('ops', 'launch')],
  ['open', tc('ops', 'open')],
  ['blocked', tc('ops', 'blocked')],
  ['forbidden', tc('ops', 'forbidden')],
  ['no_membership', tc('ops', 'no team membership')],
  ['version_conflict', tc('ops', 'version changed')],
  ['cli_unavailable', tc('ops', 'CLI unavailable')],
  ['stale_attempt', tc('ops', 'outdated attempt')],
  ['team_stopped', tc('ops', 'team stopped')],
  ['reconciliation_required', tc('ops', 'check required')],
  ['request_conflict', tc('ops', 'request changed')],
  ['invalid_workspace', tc('ops', 'invalid workspace')],
  ['workspace_failed', tc('ops', 'workspace error')],
  ['identity_unconfirmed', tc('ops', 'identity not confirmed')],
  ['delivery_failed', tc('ops', 'not delivered')],
  ['review', tc('ops', 'review')],
  ['operator', tc('ops', 'operator')],
  ['fail', tc('ops', 'fail')],
  ['escalated', tc('ops', 'escalated')],
  ['handover', tc('ops', 'handover')],
  ['answer', tc('ops', 'answer')],
  ['findings', tc('ops', 'findings')],
  ['preflight', tc('ops', 'preflight')],
  ['graph', t('Manage the graph')],
  ['spawn', t('Launch agents')],
  ['manage', t('Manage agents')],
  ['create_resource', t('Create resources')],
  ['connect', t('Connect participants')],
  ['transfer', tc('permission', 'Transfer responsibility')],
  ['catalog', t('Edit the shared catalog')],
  ['delegate', t('Delegate permissions')],
  ['redelegate', t('Delegate received permissions')],
  ['hard', t('Send urgent messages')],
  ['cli_answer', t('Answer CLI questions')],
  ['pause', t('Pause')],
  ['resume', t('Resume team')],
  ['archive', t('Archive team')],
  ['pass', 'PASS'],
])

/** The name of a code, if it has one. For what may also be free text. */
export const known = (code?: string) => code ? labels.get(code) : undefined

/** What a subscription reports. */
export const eventLabel = (event: string) => known('event_' + event) ?? event

export function label(code?: string) {
  return known(code) ?? (code ? t('Unknown') + ' · ' + code : t('Unknown'))
}

export function replacementLabel(fact: TeamFacts['replacement']) {
  if (!fact) return ''
  const next = fact.successor_id && agentLabel({ agent_id: fact.successor_id, agent_name: fact.successor_name })
  return [label('participant_replaced'), next].filter(Boolean).join(' → ')
}

/** «6 Dec, 09:05» in local time, with the year when it is not this one. Stored times carry their own zone. */
export function localTime(at: string) {
  const ms = Date.parse(at)
  if (Number.isNaN(ms)) return at
  const year = new Date(ms).getFullYear()
  return `${dayMonthIn(ms)}${year === new Date().getFullYear() ? '' : ' ' + year}, ${hoursMinutes(ms)}`
}

/** The one way AgentOps shows a moment: exact, or `ago` with the exact time in the tooltip. */
export function Stamp({ at, ago }: { at: string; ago?: boolean }) {
  return <time dateTime={at} title={ago ? localTime(at) : at}>{ago ? relativeTime(new Date(at)) : localTime(at)}</time>
}

/** A name with the ID that tells namesakes apart. A chat nobody named has only the ID, said once. */
export const withId = ({ id, name }: Pick<Option, 'id' | 'name'>) => !name || name === id ? id : name + ' · ' + id

/** Agents to pick from in a select, told apart by ID when names repeat. */
export function AgentOptions({ agents }: { agents: Option[] }) {
  return <>{agents.map(a => <option key={a.id} value={a.id}>{withId(a)}</option>)}</>
}

export function PermissionNames({ actions }: { actions: string[] }) {
  return <span title={actions.join(', ')}>{actions.map(label).join(', ') || '—'}</span>
}

export function Details({ value, children }: { value: unknown; children: ReactNode }) {
  return <details className="text-12 break-words">
    <summary className="cursor-pointer">{children}</summary>
    <code>{JSON.stringify(value)}</code>
  </details>
}

export function Revision({ value, title = t('Revision') }: { value: unknown; title?: string }) {
  const r = value as Values | undefined
  const text = typeof r?.sha === 'string' ? r.sha.slice(0, 7) : r?.note_id
    ? String(r.note_id) + ' · ' + t('Version') + ' ' + r.version : String(r?.result_id ?? t('Unknown'))
  return <Details value={value}>{title} {text}</Details>
}

export function placeLabel(kind: unknown, count?: number) {
  if (kind === 'project') return [label('workspace_project'), count && count > 1 ? count : null].filter(Boolean).join(' · ')
  if (kind === 'worktree' || kind === 'directory' || kind === 'existing') return label('workspace_' + kind)
}

/** The same in a word, where a whole row is one line: «worktree», «shared · 2». */
export function shortKind(kind: unknown, count = 1) {
  if (kind === 'project') return count > 1 ? tc('place', 'shared') + ' · ' + count : tc('place', 'project')
  return kind === 'worktree' ? tc('place', 'worktree') : kind ? tc('place', 'folder') : undefined
}

export const basename = (path: string) => path.split(/[\\/]/).filter(Boolean).at(-1) ?? path
export const shortRef = (ref: string) => ref.replace(/^refs\/heads\//, '')

export function Place({ value }: { value: unknown }) {
  const p = value as Values | undefined
  const kind = placeLabel(p?.type)
  return <Details value={value}>{[kind && t('After launch: {place}', { place: kind }), p?.resource_id, p?.repository, p?.root, p?.path, p?.branch, p?.base, p?.access && label(String(p.access))].filter(Boolean).join(' · ') || '—'}</Details>
}
