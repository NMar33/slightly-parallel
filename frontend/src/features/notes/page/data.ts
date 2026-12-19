import { useQuery, useQueryClient } from '@tanstack/react-query'

import { getJson, postJson } from '../../../lib/getJson'
import { useKeyedMutation } from '../../../lib/useKeyedMutation'
import type { Entity, Marks, NewNoteComment, NoteComment, NoteDelivery } from '../render/env'
import { parseNote, type Note, type NoteKind } from '../render/model'

/**
 * Notes on the server (backend notelib.py, routers/notes.py): the wire
 * shapes, the reads and the operator's writes (a tick, an answer, a copy,
 * an archive). Every write asks the notes again.
 */

export interface WireNote {
  id: string
  project: string
  kind: NoteKind
  title: string
  task: string
  entrypoint: string
  chat: string
  agent_id: string
  created: string
  updated: string
  versions: number
  /** Included when one specific version is read via /full?v=. */
  version?: number
  archived_at: string
  replaces: string[]
  replaced_by: string
  words: number
  body: string
  /** Included when this note is read on its own. */
  comments?: NoteComment[]
  /** Included when this note is read on its own: an earlier version's are the acts made on its own items. */
  marks?: Marks
  /** Live delivery status for this note's blocks (from msgledger). */
  delivery?: NoteDelivery
  /** Disk revision returned alongside /full so stale feeds never overwrite a newer note snapshot. */
  notes_revision?: string
  images: Array<{ id: string; caption: string; width: number; height: number; src: string }>
}

export interface Feed {
  notes: WireNote[]
  marks: Marks
  entities: Record<string, Omit<Entity, 'id'>>
  projects: string[]
  comments?: NoteComment[]
  delivery?: Record<string, NoteDelivery>
  notes_revision?: string
}

export const KEY = ['notes'] as const

export function toNote(w: WireNote, body = w.body): Note {
  return parseNote({
    id: w.id, project: w.project, kind: w.kind, task: w.task, chat: w.chat, entrypoint: w.entrypoint || undefined,
    created: w.created, updated: w.updated, versions: w.versions, body,
    replacedBy: w.replaced_by || undefined, replaces: w.replaces, images: w.images, archivedAt: w.archived_at || undefined,
  })
}

export function useNotesFeed(params: { task?: string; archived?: boolean; reviewCandidates?: boolean } = {}, enabled = true) {
  const q = new URLSearchParams()
  if (params.task) q.set('task', params.task)
  if (params.archived) q.set('archived', 'true')
  if (params.reviewCandidates) q.set('review_candidates', 'true')
  return useQuery({
    queryKey: [...KEY, 'feed', params.task ?? '', !!params.archived, !!params.reviewCandidates],
    queryFn: ({ signal }) => getJson<Feed>(`/api/notes/feed${q.size ? `?${q}` : ''}`, signal),
    enabled,
    refetchOnMount: params.task || params.reviewCandidates ? true : 'always',
  })
}

/** One note in full (/api/notes/{id}/full): shared across the Notes page,
 *  the terminal message menu and the Control Center window under one cache key
 *  (['notes', 'one', id]) so marks, comments and notesRevision refresh it together. */
export function useNoteFull(id: string | null | undefined, enabled = true) {
  const clean = id?.trim() ?? ''
  return useQuery({
    queryKey: [...KEY, 'one', clean],
    queryFn: ({ signal }) => getJson<WireNote>(`/api/notes/${encodeURIComponent(clean)}/full`, signal),
    enabled: enabled && Boolean(clean),
    retry: false,
    refetchOnMount: 'always',
  })
}

/** Parse a server `notes_revision` (colon-separated `mtime_ns:size` / `0` stamps
 *  from `notelib.feed_stamp`) into `(mtime, size)` tuples. */
function parseFeedStamp(rev: string): Array<[bigint, bigint]> | null {
  const parts = rev.split(':')
  const out: Array<[bigint, bigint]> = []
  let i = 0
  while (i < parts.length) {
    const raw = parts[i]!
    if (raw === '0') {
      out.push([0n, 0n])
      i += 1
      continue
    }
    if (raw === '?') return null
    const next = parts[i + 1]
    if (next === undefined || !/^\d+$/.test(raw) || !/^\d+$/.test(next)) return null
    out.push([BigInt(raw), BigInt(next)])
    i += 2
  }
  return out.length >= 2 ? out : null
}

/** Compare two `notes_revision` tokens from `notelib.feed_stamp`.
 *  Returns `1` if `a` is newer than `b`, `-1` if `b` is newer, `0` if equal, or `null` if incomparable. */
export function compareNotesRevision(a: string | undefined, b: string | undefined): -1 | 0 | 1 | null {
  if (!a || !b) return null
  if (a === b) return 0
  const pa = parseFeedStamp(a)
  const pb = parseFeedStamp(b)
  if (pa && pb && pa.length === pb.length) {
    let aHigher = false
    let bHigher = false
    let maxA = 0n
    let maxB = 0n
    for (let i = 0; i < pa.length; i += 1) {
      const [ma, sa] = pa[i]!
      const [mb, sb] = pb[i]!
      if (ma > maxA) maxA = ma
      if (mb > maxB) maxB = mb
      if (ma > mb || (ma === mb && sa > sb)) aHigher = true
      else if (mb > ma || (ma === mb && sb > sa)) bHigher = true
    }
    if (aHigher && !bHigher) return 1
    if (bHigher && !aHigher) return -1
    if (maxA !== maxB) return maxA > maxB ? 1 : -1
    return null
  }
  return null
}

/** True when a directly fetched note snapshot is newer than the feed's copy,
 *  so a slow or cached feed never rolls back a freshly opened or edited note. */
export function isDirectNoteFresher(
  direct: WireNote | undefined,
  inFeed: WireNote | undefined,
  feed: Feed | undefined,
  directAt: number,
  feedAt: number,
): boolean {
  if (!direct) return false
  if (!inFeed || !feed) return true
  const revCmp = compareNotesRevision(direct.notes_revision, feed.notes_revision)
  if (revCmp !== null && revCmp !== 0) return revCmp > 0
  if (revCmp === null && directAt > feedAt) return true
  if (direct.versions > inFeed.versions) return true
  if (direct.updated > inFeed.updated) return true
  if (direct.archived_at !== inFeed.archived_at && !!direct.archived_at) return true
  const feedComments = (feed.comments ?? []).filter((c) => c.note_id === direct.id).length
  if ((direct.comments?.length ?? 0) > feedComments) return true
  return false
}

/** An earlier version's text and the marks on it, read when the operator picks it; read again
 *  when the notes change (lib/notesRevision): an answer can still be given on it. */
export function useNoteVersionText(id: string, n: number | null) {
  return useQuery({
    queryKey: [...KEY, 'version', id, n],
    queryFn: ({ signal }) => getJson<WireNote>(`/api/notes/${id}/full?v=${n}`, signal),
    enabled: n != null,
    // Read again on opening it, not only on the next poll: an answer given on it
    // while it was closed shows at once (the data critic's R4 addendum).
    refetchOnMount: 'always',
  })
}

export type MarkKind = 'tick' | 'answer' | 'copy'

export function useNoteWrites() {
  const qc = useQueryClient()
  const cancelFeed = () => qc.cancelQueries({ queryKey: [...KEY, 'feed'] })
  const again = () => qc.invalidateQueries({ queryKey: KEY })
  const mark = useKeyedMutation({
    keyOf: (m: { item: string }) => m.item,
    mutationFn: (m: { item: string; kind: MarkKind; value: boolean | number | ''; version?: number }) =>
      postJson(`/api/notes/${m.item.split(':')[0]}/marks`, { item: m.item, kind: m.kind, value: m.value, version: m.version }),
    onMutate: cancelFeed,
    onSettled: (_data, _err, m) => {
      const noteId = m.item.split(':')[0]!
      const oneActive = qc.getQueryCache().find({ queryKey: [...KEY, 'one', noteId] })?.isActive() ?? false
      if (oneActive) {
        void qc.invalidateQueries({ queryKey: [...KEY, 'feed'] })
        void qc.invalidateQueries({ queryKey: [...KEY, 'version', noteId] })
        return qc.invalidateQueries({ queryKey: [...KEY, 'one', noteId] })
      }
      return again()
    },
  })
  const archive = useKeyedMutation({
    keyOf: (a: { id: string }) => a.id,
    mutationFn: (a: { id: string; archived: boolean }) =>
      postJson<{ note?: { archived_at?: string } }>(`/api/notes/${a.id}/archive`, { archived: a.archived }),
    onMutate: cancelFeed,
    onSuccess: (res, a) => {
      const archivedAt = typeof res?.note?.archived_at === 'string' ? res.note.archived_at : undefined
      if (archivedAt === undefined) return
      qc.setQueryData<WireNote>([...KEY, 'one', a.id], (one) => (one ? { ...one, archived_at: archivedAt } : one))
      qc.setQueriesData<Feed>({ queryKey: [...KEY, 'feed'] }, (feed) => {
        if (!feed?.notes.some((n) => n.id === a.id)) return feed
        return {
          ...feed,
          notes: feed.notes.map((n) => (n.id === a.id ? { ...n, archived_at: archivedAt } : n)),
        }
      })
    },
    onSettled: () => {
      // Refresh in the background so Restore/Archive unlocks immediately even while /api/notes/feed is still pending.
      void again()
    },
  })
  const comment = useKeyedMutation({
    keyOf: (m: NewNoteComment) => `${m.noteId}|${m.item || '__note__'}`,
    mutationFn: (m: NewNoteComment) => postJson<{ comment: NoteComment }>(`/api/notes/${encodeURIComponent(m.noteId)}/comments`, {
      item: m.item, section: m.section, text: m.text, request_id: m.requestId,
    }),
    onMutate: cancelFeed,
    onSuccess: ({ comment: saved }) => {
      qc.setQueriesData<Feed>({ queryKey: [...KEY, 'feed'] }, (feed) => {
        if (!feed?.notes.some((n) => n.id === saved.note_id) || feed.comments?.some((c) => c.id === saved.id)) return feed
        return { ...feed, comments: [...(feed.comments ?? []), saved] }
      })
      qc.setQueryData<WireNote>([...KEY, 'one', saved.note_id], (one) => {
        if (!one || one.comments?.some((c) => c.id === saved.id)) return one
        return { ...one, comments: [...(one.comments ?? []), saved] }
      })
      // Refresh in the background so a slow /api/notes/feed refetch does not keep
      // the comment editor and Cancel button locked after the comment is saved.
      void again()
    },
    onError: () => { void again() },
  })
  return { mark, archive, comment }
}
