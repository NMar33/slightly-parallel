import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { scoped } from '../../i18n'
import { getJson, postJson } from '../../lib/getJson'
import { copyText } from '../../lib/useCopy'

const { t } = scoped('messages')
const DRAFT_POLL_MS = 5_000
const draftKey = ['terminal', 'drafts']

export interface SavedDraft {
  id: string
  agent_id: string
  terminal_id?: string
  copy?: string
  lossy?: boolean
  restored?: boolean
}

export interface ForceDeliveryNoticeInfo {
  agent_id: string
  minutes: number
}

export interface SavedDraftsResponse {
  drafts: SavedDraft[]
  force_delivery_notice?: ForceDeliveryNoticeInfo
}

export function useSavedDrafts(enabled = true) {
  return useQuery({
    queryKey: draftKey,
    queryFn: ({ signal }) => getJson<SavedDraftsResponse>('/api/terminal/drafts', signal),
    refetchInterval: DRAFT_POLL_MS,
    retry: false,
    enabled,
  })
}

export function DraftRecovery({ draft, forceNotice }: { draft: SavedDraft; forceNotice?: ForceDeliveryNoticeInfo }) {
  const query = useQueryClient()
  const path = `/api/terminal/drafts/${encodeURIComponent(draft.id)}`
  const restore = useMutation({
    mutationFn: () => postJson<{ restored: boolean }>(`${path}/restore`, {}),
    onSuccess: () => query.invalidateQueries({ queryKey: draftKey }),
  })
  const copy = useMutation({
    mutationFn: async () => {
      const { text } = await getJson<{ text: string }>(path)
      if (!await copyText(text)) throw new Error()
    },
  })
  const dismiss = useMutation({
    mutationFn: () => postJson<{ dismissed: boolean }>(`${path}/dismiss`, draft.copy ? { copy: draft.copy } : {}),
    onSettled: () => query.invalidateQueries({ queryKey: draftKey }),
  })
  const dismissNotice = useMutation({
    mutationFn: () => postJson<{ dismissed: boolean }>('/api/terminal/drafts/force-notice/dismiss', {}),
    onSuccess: () => query.invalidateQueries({ queryKey: draftKey }),
  })
  const isLossy = !!draft.lossy
  const inTab = !draft.terminal_id || draft.terminal_id === draft.id   // not yet moved out of the tab's way
  const headline = isLossy
    ? (draft.restored
      ? t('Your terminal draft could not be saved losslessly and was restored best-effort (may be incomplete).')
      : t('Your terminal draft could not be saved losslessly; a visible copy was saved.'))
    : (inTab
      ? t('Your terminal draft was saved.')
      : t('An earlier draft of this terminal was saved in full.'))
  return (
    <div className="flex flex-col gap-6 rounded-card border border-border-subtle bg-surface px-12 py-8 text-13 text-primary">
      <div className="flex flex-wrap items-center gap-8">
        <span>{headline} {draft.agent_id && <span className="text-secondary">{draft.agent_id}</span>}</span>
        {!isLossy && inTab && (
          <button className="hover:underline disabled:opacity-60" type="button" disabled={restore.isPending}
            onClick={() => restore.mutate()}>{t('Restore draft')}</button>
        )}
        <button className="hover:underline disabled:opacity-60" type="button" disabled={copy.isPending}
          onClick={() => copy.mutate()}>{t('Copy draft')}</button>
        <button className="hover:underline disabled:opacity-60 text-secondary" type="button" disabled={dismiss.isPending}
          onClick={() => dismiss.mutate()}>{t('Dismiss')}</button>
        {restore.isError && <span role="status" className="text-secondary">{t('The draft could not be restored to this terminal.')}</span>}
        {copy.isError && <span role="status" className="text-secondary">{t('Could not copy the saved draft.')}</span>}
        {dismiss.isError && <span role="status" className="text-secondary">{t('Could not dismiss the saved draft.')}</span>}
      </div>
      {isLossy && forceNotice && (
        <div role="status" className="flex flex-wrap items-center gap-8 border-t border-border-subtle pt-6 text-12 text-secondary">
          <span>
            {t('Force draft delivery ran after {minutes} min. You can change the wait or turn it off in Settings → Agent signals.', { minutes: forceNotice.minutes })}
          </span>
          <button className="hover:underline disabled:opacity-60" type="button" disabled={dismissNotice.isPending}
            onClick={() => dismissNotice.mutate()}>{t('Got it')}</button>
          {dismissNotice.isError && <span role="status" className="text-secondary">{t('Could not dismiss the notice.')}</span>}
        </div>
      )}
    </div>
  )
}

export function ForceDeliveryNotice({ notice }: { notice: ForceDeliveryNoticeInfo }) {
  const query = useQueryClient()
  const dismissNotice = useMutation({
    mutationFn: () => postJson<{ dismissed: boolean }>('/api/terminal/drafts/force-notice/dismiss', {}),
    onSuccess: () => query.invalidateQueries({ queryKey: draftKey }),
  })
  return (
    <div role="status" className="flex flex-wrap items-center gap-8 rounded-card border border-border-subtle bg-surface px-12 py-8 text-12 text-secondary">
      <span>
        {t('Force draft delivery ran after {minutes} min. You can change the wait or turn it off in Settings → Agent signals.', { minutes: notice.minutes })}
        {notice.agent_id && <> <span className="text-primary">{notice.agent_id}</span></>}
      </span>
      <button className="hover:underline disabled:opacity-60 text-primary" type="button" disabled={dismissNotice.isPending}
        onClick={() => dismissNotice.mutate()}>{t('Got it')}</button>
      {dismissNotice.isError && <span role="status" className="text-secondary">{t('Could not dismiss the notice.')}</span>}
    </div>
  )
}
