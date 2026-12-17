/**
 * Git backup, by project (Settings › Backups, under the "Git backup"
 * switch). The switch above is the answer for every project — on for all or
 * off for all; here a project can be given an answer of its own, in either
 * direction, and taken back to the general one. A row is one copy — a
 * repository's — with every project connected to that repository inside it,
 * each with its own switch: where the copy is, how large and how old is said
 * once.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect } from 'react'

import { Button } from '../../components/primitives'
import { Switch } from '../../components/Switch'
import { LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/pages'
import { fail, getJson, postJson } from '../../lib/getJson'
import { SETTINGS_CHANNEL } from '../../lib/settings'
import { bytes } from '../../utils/format'

export const MIRROR_QUERY_KEY = ['git-backup'] as const
const AMBER = { color: 'var(--status-amber)' }
/** The list is read again this often: a copy's age moves, a turn ends. */
const REFRESH_MS = 30_000

/** A project with its answer: its own (true, false) or null when it follows the general setting, and what that makes. */
export type Member = { project: string; own: boolean | null; on: boolean }

/** One copy: a repository's, with every project connected to that repository. */
export type MirrorRow = {
  members: Member[]
  /** Whether the copy is made: any of its projects is on. */
  copied: boolean
  mirror: string
  exists: boolean
  behind_seconds: number | null
  error: string
  branches: number
  bytes: number
  kept: Array<{ ref: string; branch: string; days_left: number | null; restore: string }>
  /** Known to be current, as a deletion would ask it; if not, why. */
  current?: boolean
  why?: string
  /** Why no copy may be made at this place; empty when it may. */
  refused?: string
}

export type MirrorState = {
  enabled: boolean
  every_minutes: number
  /** The folder of the copies, where it comes from, and why it cannot be used (empty when it can). */
  root: string
  root_source?: 'data folder' | 'setting' | 'SP_MIRROR_ROOT'
  root_error?: string
  kept_days: number
  stale_seconds: number
  total_bytes: number
  mirrors: MirrorRow[]
  /** Copies of repositories no connected project points at any more: kept, not written to. */
  former: Array<{ source: string; mirror: string; bytes: number; kept: MirrorRow['kept'] }>
  /** Connected folders that are not on the disk, each with its project's answer. */
  missing_folders: Array<Member & { folder: string }>
}

function age(row: MirrorRow, stale: number): { text: string; late: boolean } {
  if (!row.copied && !row.exists) return { text: t('no copy'), late: false }
  if (row.behind_seconds == null) return { text: row.copied ? t('no copy yet') : t('no copy'), late: false }
  const minutes = Math.floor(row.behind_seconds / 60)
  const text = minutes < 90 ? t('copied {n} min ago', { n: minutes }) : t('copied {n} h ago', { n: Math.floor(minutes / 60) })
  return { text, late: row.copied && row.behind_seconds > stale }
}

/**
 * Where a store of the server's own is kept, and by whose word: inside the
 * data folder (nothing chosen), the folder chosen in its setting, or the
 * one an environment variable names — the variable goes first, and this
 * line says so. One line of one kind for every such store.
 */
export function StoredIn({ text, source, variable, error }: {
  text: string; source: 'default' | 'setting' | 'variable'; variable: string; error?: string
}) {
  return (
    <p className="m-0 text-12 text-secondary break-words" data-place data-source={source}>
      {text}{' '}
      <span className="text-tertiary">
        ({source === 'setting' ? t('the folder chosen above')
          : source === 'variable' ? t('set by the variable {name}, which goes before the setting', { name: variable })
            : t('inside the data folder')})
      </span>
      {error && <span style={AMBER} role="alert"> · {error}</span>}
    </p>
  )
}

/** A project's name, its switch, whose answer it shows, and the way back to the general one. */
function Answer({ member, busy, set }: { member: Member; busy: boolean; set: (project: string, enabled: boolean | null) => void }) {
  return (
    <>
      <span className="w-[200px] min-w-0 truncate text-13 font-mono text-primary" title={member.project}>{member.project}</span>
      <Switch on={member.on} disabled={busy} label={t('Git backup of {project}', { project: member.project })}
        text={member.on ? t('on') : t('off')} onChange={(next) => set(member.project, next)} />
      <span className="w-[112px] text-11 font-mono text-tertiary" data-whose={member.own == null ? 'general' : 'own'}>
        {member.own == null ? t('as for all') : t('its own answer')}
      </span>
      {member.own != null && (
        <Button variant="text" size="bare" disabled={busy}
          aria-label={t('Reset {project} to the general setting', { project: member.project })}
          onClick={() => set(member.project, null)}>{t('reset')}</Button>
      )}
    </>
  )
}

export function GitBackupProjects() {
  const client = useQueryClient()
  const query = useQuery({
    queryKey: MIRROR_QUERY_KEY,
    queryFn: ({ signal }) => getJson<MirrorState>('/api/mirror', signal),
    refetchInterval: REFRESH_MS,
  })
  // The general switch saved in another window changes what every project here inherits.
  useEffect(() => {
    let channel: BroadcastChannel | undefined
    const again = () => void client.invalidateQueries({ queryKey: MIRROR_QUERY_KEY })
    try { channel = new BroadcastChannel(SETTINGS_CHANNEL) } catch { /* the list is still read again on its interval */ }
    channel?.addEventListener('message', again)
    return () => { channel?.removeEventListener('message', again); channel?.close() }
  }, [client])
  const mutation = useMutation({
    mutationFn: ({ project, enabled }: { project: string; enabled: boolean | null }) =>
      postJson<MirrorState>(`/api/mirror/projects/${encodeURIComponent(project)}`, { enabled }),
    onSuccess: (state) => {
      client.setQueryData(MIRROR_QUERY_KEY, state)
      // Another window of Settings shows this project too: tell it, as a saved setting is told.
      try {
        const channel = new BroadcastChannel(SETTINGS_CHANNEL)
        channel.postMessage(null)
        channel.close()
      } catch { /* that window still reads the list again on its interval */ }
    },
    onError: fail,
  })
  const set = (project: string, enabled: boolean | null) => mutation.mutate({ project, enabled })
  const state = query.data
  if (!state) {
    return query.isError
      ? <p className="text-12 text-secondary" role="alert">{t('The git backups could not be read.')}</p>
      : <p className="text-12 text-tertiary" role="status">{t('Reading the git backups…')}</p>
  }
  // A project whose every folder is gone has no copy to stand in: it keeps a line of its own, with its switch.
  const withCopy = new Set(state.mirrors.flatMap((row) => row.members.map((m) => m.project)))
  const gone = state.missing_folders.filter((m, i, all) => !withCopy.has(m.project) && all.findIndex((o) => o.project === m.project) === i)
  // Where the copies are kept and by whose word: shown whether anything is on or not.
  const place = (
    <StoredIn text={t('The copies are kept in {folder}', { folder: state.root })} error={state.root_error}
      source={state.root_source === 'SP_MIRROR_ROOT' ? 'variable' : state.root_source === 'setting' ? 'setting' : 'default'}
      variable="SP_MIRROR_ROOT" />
  )
  if (state.mirrors.length === 0 && gone.length === 0 && state.former.length === 0) {
    return (
      <div className="flex flex-col gap-8 min-w-0" data-git-backup>
        {place}
        <p className="m-0 text-12 text-tertiary">{t('No connected project has a git repository.')}</p>
      </div>
    )
  }
  return (
    <div className="flex flex-col gap-8 min-w-0" data-git-backup>
      <div className="flex items-baseline gap-8 flex-wrap">
        <span className={LABEL}>{t('Git backup by project')}</span>
        <span className="text-11 text-tertiary">
          {state.enabled ? t('The switch above is on for all; a project can be left out here.') : t('The switch above is off for all; a project can be turned on here.')}
        </span>
      </div>
      {place}
      <ul className="m-0 p-0 list-none flex flex-col">
        {state.mirrors.map((row) => {
          const when = age(row, state.stale_seconds)
          return (
            <li key={row.mirror} data-copy={row.mirror}
              className="flex flex-col gap-2 py-6 border-t border-border-subtle first:border-t-0 min-w-0">
              {row.members.map((member, i) => (
                <div key={member.project} data-project={member.project} className="flex items-center gap-12 flex-wrap min-w-0">
                  <Answer member={member} busy={mutation.isPending} set={set} />
                  {i === 0 && (
                    <>
                      <span className="ml-auto text-11 font-mono text-secondary tabular" data-size>{row.exists ? bytes(row.bytes) : '—'}</span>
                      <span className="w-[132px] text-right text-11 font-mono text-tertiary" data-age data-late={when.late || undefined} style={when.late ? AMBER : undefined}>{when.text}</span>
                    </>
                  )}
                </div>
              ))}
              {row.refused && !state.root_error && (
                <span className="text-11 break-words" style={AMBER} data-refused>{t('No copy can be made here: {why}', { why: row.refused })}</span>
              )}
              {(row.members.length > 1 || row.error || row.kept.length > 0 || row.exists) && (
                <span className="text-11 text-tertiary break-words" data-about>
                  {row.members.length > 1 && <>{t('One copy for these projects: the repository is shared; it is copied when any of them is on.')} </>}
                  {row.exists && <span className="font-mono">{row.mirror}</span>}
                  {row.kept.length > 0 && <> · {t('kept versions of deleted or rebuilt branches: {n}', { n: row.kept.length })}</>}
                  {row.error && <span style={AMBER}> · {row.error}</span>}
                </span>
              )}
            </li>
          )
        })}
        {gone.map((member) => (
          <li key={`gone:${member.project}`} data-copy=""
            className="flex flex-col gap-2 py-6 border-t border-border-subtle first:border-t-0 min-w-0">
            <div data-project={member.project} className="flex items-center gap-12 flex-wrap min-w-0">
              <Answer member={member} busy={mutation.isPending} set={set} />
              <span className="ml-auto w-[132px] text-right text-11 font-mono text-tertiary">{t('no copy')}</span>
            </div>
          </li>
        ))}
      </ul>
      <p className="m-0 text-12 text-secondary" data-total>
        {t('All copies together: {size}', { size: bytes(state.total_bytes) })}
      </p>
      {state.former.map((f) => (
        <p key={f.mirror} className="m-0 text-11 text-tertiary break-words" data-former>
          {t('Earlier source: {source}', { source: f.source || t('unknown') })} · <span className="font-mono">{f.mirror}</span> · {bytes(f.bytes)}
          {' · '}{t('kept versions of deleted or rebuilt branches: {n}', { n: f.kept.length })}
          {' · '}{t('Nothing is copied into it any more; what it keeps stays its {days} days.', { days: state.kept_days })}
        </p>
      ))}
      {state.missing_folders.filter((m) => m.on).map((m) => (
        <p key={`${m.project}:${m.folder}`} className="m-0 text-12" style={AMBER} role="alert">
          {t('The folder of {project} is not on the disk: {folder}', { project: m.project, folder: m.folder })}
        </p>
      ))}
    </div>
  )
}
