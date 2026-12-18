/**
 * Where a store of the server's own is kept, and by whose word: inside the
 * data folder (nothing chosen), in the legacy sibling folder, in the folder
 * chosen in its setting, or in the one an environment variable names — the
 * variable goes first, and this line says so. One line of one kind for every
 * such store, rendered right under its folder setting.
 */

import { useQuery } from '@tanstack/react-query'

import { CopyButton } from '../../components/CopyButton'
import { t } from '../../i18n/scope/pages'
import { getJson } from '../../lib/getJson'

export const MIRROR_QUERY_KEY = ['git-backup'] as const
export const BACKUP_QUERY_KEY = ['backup', 'state'] as const
const AMBER = { color: 'var(--status-amber)' }
const COPY = 'inline-flex items-center gap-4 text-11 text-tertiary hover:text-brand shrink-0'
const REFRESH_MS = 30_000

export type PlaceSource = 'default' | 'sibling' | 'setting' | 'variable' | ''

/** Translate a server ``root_source`` string into the UI source kind once for every store. */
export function resolveSourceKind(rootSource: string | undefined, variable: string): PlaceSource {
  if (rootSource === variable) return 'variable'
  if (rootSource === 'setting') return 'setting'
  if (rootSource === 'sibling') return 'sibling'
  if (rootSource === 'data folder') return 'default'
  return ''
}

export function StoredIn({ label, refusedLabel, folder, rootSource, variable, error, kind }: {
  label: string
  refusedLabel?: string
  folder: string
  rootSource?: string
  variable: string
  error?: string
  kind?: string
}) {
  const source = resolveSourceKind(rootSource, variable)
  const heading = error && refusedLabel ? refusedLabel : label
  const sourceLabel = source === 'setting' ? t('the folder chosen above')
    : source === 'variable' ? t('set by the variable {name}, which goes before the setting', { name: variable })
      : source === 'sibling' ? (error
        ? t('the folder beside the data folder')
        : t('the folder beside the data folder, where your backups already are'))
        : source === 'default' ? t('default, inside the data folder')
          : ''
  return (
    <p
      className="m-0 text-12 text-secondary break-words flex flex-wrap items-baseline gap-x-8 gap-y-2 min-w-0"
      data-place={kind ?? ''}
      data-source={source}
      data-refused-place={error ? '1' : undefined}
    >
      <span data-place-text>
        {heading}{' '}
        <code className="font-mono text-11 text-primary select-all break-all">{folder}</code>
        {sourceLabel && (
          <>
            {' '}
            <span className="text-tertiary">({sourceLabel})</span>
          </>
        )}
        {error && <span style={AMBER} role="alert"> · {error}</span>}
      </span>
      {!error && folder && (
        <CopyButton
          key={folder}
          text={folder}
          title={t('Copy path')}
          label={t('Copy path')}
          className={COPY}
        />
      )}
    </p>
  )
}

interface BackupPlaceState {
  backup_root: string
  root_source?: string
  root_error?: string
}

/** Where data backups currently live, shown under Settings › Backups › Data backups folder. */
export function DataBackupPlace() {
  const { data } = useQuery<BackupPlaceState>({
    queryKey: BACKUP_QUERY_KEY,
    queryFn: ({ signal }) => getJson<BackupPlaceState>('/api/backup', signal),
    refetchInterval: REFRESH_MS,
  })
  if (!data?.backup_root) return null
  return (
    <StoredIn
      kind="backup"
      label={t('Data backups are kept in')}
      refusedLabel={t('Data backups cannot use')}
      folder={data.backup_root}
      rootSource={data.root_source}
      variable="SP_BACKUP_ROOT"
      error={data.root_error}
    />
  )
}

interface MirrorPlaceState {
  root: string
  root_source?: string
  root_error?: string
}

/** Where git backup copies currently live, shown under Settings › Backups › Git backup folder. */
export function GitBackupPlace() {
  const { data } = useQuery<MirrorPlaceState>({
    queryKey: MIRROR_QUERY_KEY,
    queryFn: ({ signal }) => getJson<MirrorPlaceState>('/api/mirror', signal),
    refetchInterval: REFRESH_MS,
  })
  if (!data?.root) return null
  return (
    <StoredIn
      kind="mirror"
      label={t('The copies are kept in')}
      refusedLabel={t('The copies cannot use')}
      folder={data.root}
      rootSource={data.root_source}
      variable="SP_MIRROR_ROOT"
      error={data.root_error}
    />
  )
}
