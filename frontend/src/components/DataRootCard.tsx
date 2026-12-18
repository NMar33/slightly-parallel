import { ApiError, getJson, postJson } from '../lib/getJson'
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { ConfirmDialog } from './ConfirmDialog'
import { Button, Input } from './primitives'
import { notifyDataRootSwitch } from '../lib/settings'
import { t } from '../i18n/scope/shell'

type SyncedFolder = { provider: string; root: string }
type StorageSafety = { sync: SyncedFolder | null; conflicts: string[] }
type ProposedFolder = { path: string; sync: SyncedFolder; local: string | null }

const STORAGE_SAFETY_POLL_MS = 30_000

function SyncNotice({ sync }: { sync: SyncedFolder }) {
  return (
    <div className="text-12 text-secondary" role="status">
      <p className="text-status-amber">
        {t('{provider} synchronizes {path}', { provider: sync.provider, path: sync.root })}
      </p>
      <p>{t('An external sync client can replace active files with older copies. Keep working data on a local disk and sync completed backups.')}</p>
    </div>
  )
}

/**
 * DataRootCard — the one piece of environment config editable from the UI.
 *
 * Posts to /api/setup/data-root: the server validates the path, persists
 * SCAN_DATA_ROOT to .env, and hot-swaps the running app — every open page
 * shows the new root after the query-cache invalidation below, no restart.
 * Shared by the Setup journey (step 1) and the Settings page.
 */
export function DataRootCard({
  current,
  bare = false,
  confirmSwitch = false,
}: {
  current: string
  /** Render without the card frame (embedded inside another card). */
  bare?: boolean
  /** Ask for confirmation before switching the active data folder (Settings page). */
  confirmSwitch?: boolean
}) {
  const queryClient = useQueryClient()
  const [path, setPath] = useState(current)
  const [proposed, setProposed] = useState<ProposedFolder | null>(null)
  const [confirming, setConfirming] = useState(false)
  useEffect(() => setPath(current), [current])
  const safety = useQuery({
    queryKey: ['setup', 'storage-safety', current],
    queryFn: ({ signal }) => getJson<StorageSafety>('/api/setup/storage-safety', signal),
    refetchInterval: STORAGE_SAFETY_POLL_MS,
  })

  const change = useMutation({
    mutationFn: async ({ path, allowSync }: { path: string; allowSync?: boolean }) => {
      // Pause queued settings writes while switching roots; commit drops them on
      // success, while cancel preserves undo/queue state if the server refuses.
      notifyDataRootSwitch(queryClient, 'begin')
      try {
        const res = await postJson<{ data_root: string }>('/api/setup/data-root', { path, allow_sync: allowSync })
        notifyDataRootSwitch(queryClient, 'commit')
        return res
      } catch (err) {
        notifyDataRootSwitch(queryClient, 'cancel')
        throw err
      }
    },
    onSuccess: (data) => {
      setProposed(null)
      toast.success(t('Data folder changed to {path}', { path: data.data_root }))
      // Every view reads from the new root now.
      void queryClient.invalidateQueries()
    },
    onError: (err: Error, request) => {
      if (err instanceof ApiError && err.status === 409) {
        const detail = err.body as Omit<ProposedFolder, 'path'> | null
        if (detail?.sync?.provider) {
          setProposed({ path: request.path, ...detail })
          return
        }
      }
      toast.error(err.message)
    },
  })

  const changed = path.trim() !== '' && path.trim() !== current
  const pendingNotice = proposed?.path === path.trim() ? proposed : null
  const conflicts = safety.data?.conflicts ?? []

  const body = (
    <>
      <p className="text-12 text-secondary leading-relaxed max-w-reading">
        {t('The folder that holds all recorded data: chats, scans, decisions and the other entries of every project. Choose any existing folder; the change applies at once, without a restart. Data in the old folder is not moved. Projects connected with the old path show as stale until you connect them again.')}
      </p>
      {safety.data?.sync && <SyncNotice sync={safety.data.sync} />}
      {conflicts.length > 0 && (
        <div className="text-12 text-secondary" role="status">
          <p className="text-status-amber">{t('Sync conflict copies found')}</p>
          <ul className="pl-20 list-disc">
            {conflicts.map((copy) => <li key={copy} className="break-all"><code>{copy}</code></li>)}
          </ul>
        </div>
      )}
      <div className="flex gap-8 items-center max-w-[640px]">
        <Input
          value={path}
          onChange={(e) => {
            setProposed(null)
            setPath(e.currentTarget.value)
          }}
          placeholder="/absolute/path/to/data-folder"
          aria-label={t('Data root path')}
          className="font-mono flex-1 min-w-0"
        />
        <Button
          variant="secondary"
          disabled={!changed || change.isPending}
          onClick={() => {
            if (confirmSwitch) {
              setConfirming(true)
            } else {
              change.mutate({ path: path.trim() })
            }
          }}
        >
          {change.isPending ? t('Switching…') : t('Change')}
        </Button>
      </div>
      {confirming && (
        <ConfirmDialog
          danger
          title={t('Switch data folder?')}
          body={t('Switch data folder from {from} to {to}? Data in the old folder is not moved and connected projects may show as stale.', {
            from: current || t('none'),
            to: path.trim(),
          })}
          confirmLabel={t('Switch data folder')}
          pending={change.isPending}
          onClose={() => setConfirming(false)}
          onConfirm={() => {
            setConfirming(false)
            change.mutate({ path: path.trim() })
          }}
        />
      )}
      {pendingNotice && (
        <div className="flex flex-col gap-8">
          <SyncNotice sync={pendingNotice.sync} />
          <div className="flex flex-wrap gap-8">
            {pendingNotice.local && (
              <Button variant="secondary" onClick={() => {
                setPath(pendingNotice.local ?? '')
                setProposed(null)
              }}>{t('Choose the local default')}</Button>
            )}
            <Button variant="secondary" disabled={change.isPending}
                    onClick={() => change.mutate({ path: pendingNotice.path, allowSync: true })}>
              {t('Use this synced folder')}
            </Button>
          </div>
        </div>
      )}
      <code className="text-10 text-tertiary">
        SCAN_DATA_ROOT · saved in .env
      </code>
    </>
  )

  if (bare) return <div className="flex flex-col gap-12">{body}</div>
  return (
    <section className="rounded-card border border-border-subtle bg-surface p-24 flex flex-col gap-12">
      <h2 className="text-16 font-semibold text-primary">{t('Data folder')}</h2>
      {body}
    </section>
  )
}
