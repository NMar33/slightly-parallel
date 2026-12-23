/**
 * SP Aqua's reads and writes against the terminal API.
 *
 * The list of terminals is the one every page shares (`useTerminals`), read
 * every two seconds while this window is in front. The routes this window
 * adds — groups, sleep and wake, restore, typing — are detected, not
 * assumed: a server without one answers 404 and the control it drives is
 * not drawn.
 */

import type { TeamFacts } from '../../agentops/view'
import type { WorkspaceCheck } from '../../agentops/WorkspaceState'
import { useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import type { TransferNotice } from '../../agentops/transferNotice'
import { getJson, postJson } from '../../../lib/getJson'
import { useTerminals, type TermSession } from '../../../lib/terminal'
import { markNamed } from './tabs/facts'
import { openWithTerminalLimit } from '../../../lib/terminalLimit'
import type { AquaSession, Group, Role, TerminalCloseState } from './model'
import { t } from '../../../i18n/scope/aqua'

/** A route this server does not have: null, so the caller hides what needs it. */
const absent = (e: unknown): null => {
  const status = (e as { status?: number } | null)?.status
  if (status === 404 || status === 405) return null
  throw e
}

export function useSessions() {
  const q = useTerminals(true)
  const sessions = useMemo(() => (q.data?.sessions ?? []) as unknown as AquaSession[], [q.data])
  // The rows carry `asleep` once the server knows sleep: the switch shows then.
  const canSleep = sessions.some((s) => 'asleep' in s || 'role' in s)
  // The server's own network check (stall.tsx draws one band from it).
  const networkDownSince = q.data?.network?.down_since ?? null
  return { sessions, loaded: !!q.data, canSleep, networkDownSince }
}

export const readActionSessions = () =>
  getJson<{ sessions: AquaSession[] }>('/api/terminal/sessions?fresh=true').then((d) => d.sessions ?? [])

export function useGroups() {
  return useQuery({
    queryKey: ['terminal', 'groups'],
    queryFn: ({ signal }) => getJson<{ groups: Group[] }>('/api/terminal/groups', signal).then((d) => d.groups ?? [], absent),
    staleTime: 30_000,
    retry: false,
  })
}

export interface RestoreRow extends TeamFacts { id: string; label: string; project?: string; workspace_check?: WorkspaceCheck }
export interface RestoreResult extends TransferNotice {
  id: string; label: string; ok: boolean; status?: 'restored' | 'waiting' | 'failed' | 'already_open' | 'skipped'; error?: string; reason?: 'replaced' | 'not_member' | 'membership_unavailable'
}

export interface RestoreProgress { total: number; current: string; results: RestoreResult[] }
const RESTORE_POLL_MS = 1_000

export function useRestoreNeeded(running = false, teamMode = false) {
  return useQuery({
    queryKey: teamMode ? ['terminal', 'restore', 'teams'] : ['terminal', 'restore'],
    queryFn: ({ signal }) => getJson<{ needed: number; sessions: RestoreRow[]; progress?: RestoreProgress | null }>('/api/terminal/restore', signal).catch(absent),
    staleTime: teamMode ? 0 : Infinity,
    refetchInterval: (query) => running || query.state.data?.progress ? RESTORE_POLL_MS : false,
    retry: false,
  })
}

export interface ServiceStatus {
  id: string
  label: string
  kind: 'codex' | 'server'
  state: 'up' | 'down'
  reason: string
  terminal_fallback?: boolean
  error?: string
}

const SERVICE_STATUS_POLL_MS = 15_000

export function useServices(enabled: boolean) {
  return useQuery({
    queryKey: ['terminal', 'services'],
    queryFn: ({ signal }) => getJson<{ services: ServiceStatus[] }>('/api/terminal/services', signal)
      .then((data) => data.services, absent),
    enabled,
    refetchInterval: SERVICE_STATUS_POLL_MS,
    retry: false,
  })
}

/** The snapshot a tile shows: the terminal's screen as text, read slowly and only while asked for. */
export function useSnapshot(s: AquaSession, on: boolean) {
  const tmux = s.backend === 'tmux'
  return useQuery({
    queryKey: ['terminal', 'snapshot', s.id],
    queryFn: ({ signal }) => postJson<{ text: string }>(`/api/terminal/sessions/${encodeURIComponent(s.id)}/capture`, { mode: 'screen' }, signal).then((d) => d.text ?? ''),
    enabled: on && tmux,
    refetchInterval: on && tmux ? 5000 : false,
    refetchIntervalInBackground: false,
    staleTime: 4000,
    retry: false,
  })
}

const failed = (what: string) => (e: unknown) => {
  toast.error(t('{what}: {error}', { what, error: e instanceof Error ? e.message : String(e) }))
  return null
}

/** A failed write: its message, toasted unless the caller shows it itself. */
const said = (quiet: boolean, what: string) => (e: unknown): string => {
  if (!quiet) failed(what)(e)
  return e instanceof Error ? e.message : String(e)
}

export function useAquaActions() {
  const qc = useQueryClient()
  const refresh = () => void qc.invalidateQueries({ queryKey: ['terminal'] })
  const sid = (id: string) => `/api/terminal/sessions/${encodeURIComponent(id)}`
  return {
    /** A new terminal, handed back (never shown in the app's drawer). */
    open: async (req: { kind: 'shell' | 'resume' | 'start'; project?: string; cwd?: string; label?: string; command?: string; agent?: string; task_id?: string; role?: Role; group?: string; expected_cwd?: string; resume_revision?: string }) => {
      const d = await openWithTerminalLimit(req, () =>
        postJson<{ session: AquaSession }>('/api/terminal/sessions', { ...req, actor: 'operator' }),
      ).catch(failed(t('The terminal did not open')))
      refresh()
      return d?.session ?? null
    },
    /** Closes a terminal; the error, or null. `quiet`: no toast, the caller shows the error (the «Close unneeded» page). */
    close: async (id: string, quiet = false, expected?: TerminalCloseState): Promise<string | null> => {
      const error = await postJson(`${sid(id)}/close`, { actor: 'operator', expected }).then(() => null, said(quiet, t('The terminal did not close')))
      refresh()
      return error
    },
    rename: async (id: string, label: string) => {
      const result = await postJson<{ session: { label: string } }>(`${sid(id)}/rename`, { label, actor: 'operator' })
        .catch(failed(t('The terminal was not renamed')))
      if (result) {
        const key = ['terminal', 'sessions']
        await qc.cancelQueries({ queryKey: key, exact: true })
        qc.setQueryData<{ sessions: TermSession[] }>(key, (list) => list && ({
          ...list, sessions: list.sessions.map((s) => s.id === id ? { ...s, label: result.session.label } : s),
        }))
        markNamed(id)
      }
      refresh()
    },
    /** Puts a chat to sleep; the error, or null. `quiet` as for close. */
    sleep: async (id: string, quiet = false): Promise<string | null> => {
      const error = await postJson(`${sid(id)}/sleep`, { actor: 'operator' }).then(() => null, said(quiet, t('The chat did not go to sleep')))
      refresh()
      return error
    },
    wake: async (id: string, expected?: { expected_agent: string; wake_revision: string; expected_cwd: string }, onFailure?: (reason: string) => void) => {
      const result = await postJson<TransferNotice & { session: AquaSession }>(`${sid(id)}/wake`, { actor: 'operator', ...expected }).catch((error: unknown) => {
        const reason = said(!!onFailure, t('The chat did not wake'))(error)
        onFailure?.(reason)
        return null
      })
      if (result?.workspace_transferred_to) void import('../../agentops/transferNotice').then(m => m.notifyTransfer(qc, result)).catch(() => undefined)
      refresh()
      return result?.session ?? null
    },
    resumeAgent: async (id: string, agent: string) => {
      try {
        const result = await postJson<TransferNotice & { status: 'restored' | 'waiting'; reason: string }>(
          `${sid(id)}/resume-agent`, { actor: 'operator', agent })
        if (result?.workspace_transferred_to) void import('../../agentops/transferNotice').then(m => m.notifyTransfer(qc, result)).catch(() => undefined)
        return result
      } finally { refresh() }
    },
    setGroup: async (id: string, group: string) => {
      const result = await postJson(`${sid(id)}/group`, { group, actor: 'operator' }).catch(failed(t('The chat did not move')))
      refresh()
      return !!result
    },
    newGroup: async (name: string, color: number, project?: string, tabs?: string[]) => {
      const d = await postJson<{ group: Group }>('/api/terminal/groups', { name, color, project, tabs, actor: 'operator' }).catch(failed(t('The group was not made')))
      refresh()
      return d?.group ?? null
    },
    moveTabs: async (tabs: string[], project: string, group: string) => {
      const result = await postJson('/api/terminal/groups/move', { tabs, project, group, actor: 'operator' }).catch(failed(t('The tabs did not move')))
      refresh()
      return !!result
    },
    editGroup: async (gid: string, patch: { name?: string; color?: number }) => {
      await postJson(`/api/terminal/groups/${encodeURIComponent(gid)}`, { ...patch, actor: 'operator' }).catch(failed(t('The group was not changed')))
      refresh()
    },
    removeGroup: async (gid: string) => {
      await postJson(`/api/terminal/groups/${encodeURIComponent(gid)}/remove`, { actor: 'operator' }).catch(failed(t('The group was not removed')))
      refresh()
    },
    restore: async (activeOnly = false): Promise<RestoreResult[] | null> => {
      const d = await postJson<{ results: RestoreResult[] }>('/api/terminal/restore', { actor: 'operator', ...(activeOnly && { active_only: true }) }).catch(failed(t('Restore did not run')))
      for (const row of d?.results ?? []) if (row?.workspace_transferred_to) void import('../../agentops/transferNotice').then(m => m.notifyTransfer(qc, row)).catch(() => undefined)
      refresh()
      return d?.results ?? null
    },
  }
}

/** One typing tick: 'gone' when the server has no such route. */
export async function sendTyping(sid: string, keys: number): Promise<'ok' | 'gone'> {
  try {
    await postJson('/api/terminal/typing', { sid, keys, actor: 'operator' })
    return 'ok'
  } catch (e) {
    const status = (e as { status?: number }).status
    return status === 404 || status === 405 ? 'gone' : 'ok'
  }
}
