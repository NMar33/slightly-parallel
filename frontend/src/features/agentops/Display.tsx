import type { ReactNode } from 'react'
import { t, tc } from '../../i18n/scope/aqua'
import type { Values } from './view'

const labels = new Map([
  ['connected', tc('ops', 'connected')],
  ['started', tc('ops', 'started')],
  ['waiting', tc('ops', 'waiting')],
  ['available', tc('ops', 'available')],
  ['unavailable', tc('ops', 'unavailable')],
  ['busy', tc('ops', 'busy')],
  ['exhausted', tc('ops', 'exhausted')],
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
  ['replaced', tc('ops', 'replaced')],
  ['cancelled', tc('ops', 'cancelled')],
  ['archived', tc('ops', 'archived')],
  ['paused', tc('ops', 'paused')],
  ['active', tc('ops', 'active')],
  ['unknown', tc('ops', 'unknown')],
  ['cli', tc('ops', 'cli')],
  ['agent', tc('ops', 'agent')],
  ['timer', tc('ops', 'timer')],
  ['server', tc('ops', 'server')],
  ['workspace_project', t('Shared project directory')],
  ['workspace_worktree', t('Own copy')],
  ['workspace', tc('ops', 'workspace')],
  ['worktree', tc('ops', 'worktree')],
  ['delivery', tc('ops', 'delivery')],
  ['identity', tc('ops', 'identity')],
  ['session', tc('ops', 'session')],
  ['launch', tc('ops', 'launch')],
  ['open', tc('ops', 'open')],
  ['blocked', tc('ops', 'blocked')],
  ['forbidden', tc('ops', 'forbidden')],
  ['no_membership', tc('ops', 'no_membership')],
  ['version_conflict', tc('ops', 'version_conflict')],
  ['cli_unavailable', tc('ops', 'cli_unavailable')],
  ['stale_attempt', tc('ops', 'stale_attempt')],
  ['team_stopped', tc('ops', 'team_stopped')],
  ['reconciliation_required', tc('ops', 'reconciliation_required')],
  ['request_conflict', tc('ops', 'request_conflict')],
  ['invalid_workspace', tc('ops', 'invalid_workspace')],
  ['workspace_failed', tc('ops', 'workspace_failed')],
  ['identity_unconfirmed', tc('ops', 'identity_unconfirmed')],
  ['delivery_failed', tc('ops', 'delivery_failed')],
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
  ['transfer', t('Transfer responsibility')],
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

export function label(code?: string) {
  return code ? labels.get(code) ?? t('Unknown') + ' · ' + code : t('Unknown')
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

export function Revision({ value }: { value: unknown }) {
  const r = value as Values | undefined
  const text = typeof r?.sha === 'string' ? r.sha.slice(0, 7) : r?.note_id
    ? String(r.note_id) + ' · ' + t('Version') + ' ' + r.version : String(r?.result_id ?? t('Unknown'))
  return <Details value={value}>{t('Revision')} {text}</Details>
}

export function placeLabel(kind: unknown, count?: number) {
  if (kind === 'project') return [label('workspace_project'), count && count > 1 ? count : null].filter(Boolean).join(' · ')
  if (kind === 'worktree') return label('workspace_worktree')
}

export function Place({ value }: { value: unknown }) {
  const p = value as Values | undefined
  const kind = placeLabel(p?.type)
  return <Details value={value}>{[kind && t('After launch: {place}', { place: kind }), p?.root, p?.path, p?.branch, p?.base].filter(Boolean).join(' · ') || '—'}</Details>
}
