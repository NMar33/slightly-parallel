import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { scoped } from '../../i18n'
import { getJson, postJson } from '../../lib/getJson'
import { copyText } from '../../lib/useCopy'

const { t } = scoped('messages')
const DRAFT_POLL_MS = 5_000
const draftKey = ['terminal', 'drafts']

interface SavedDraft {
  id: string
  agent_id: string
}

export function useSavedDrafts(enabled = true) {
  return useQuery({
    queryKey: draftKey,
    queryFn: ({ signal }) => getJson<{ drafts: SavedDraft[] }>('/api/terminal/drafts', signal),
    refetchInterval: DRAFT_POLL_MS,
    retry: false,
    enabled,
  })
}

export function DraftRecovery({ draft }: { draft: SavedDraft }) {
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
  return (
    <div className="flex flex-wrap items-center gap-8 rounded-card border border-border-subtle bg-surface px-12 py-8 text-13 text-primary">
      <span>{t('Your terminal draft was saved.')} {draft.agent_id && <span className="text-secondary">{draft.agent_id}</span>}</span>
      <button className="hover:underline disabled:opacity-60" type="button" disabled={restore.isPending}
        onClick={() => restore.mutate()}>{t('Restore draft')}</button>
      <button className="hover:underline disabled:opacity-60" type="button" disabled={copy.isPending}
        onClick={() => copy.mutate()}>{t('Copy draft')}</button>
      {restore.isError && <span role="status" className="text-secondary">{t('The draft could not be restored to this terminal.')}</span>}
      {copy.isError && <span role="status" className="text-secondary">{t('Could not copy the saved draft.')}</span>}
    </div>
  )
}
