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
  images: Array<{ id: string; caption: string; width: number; height: number; src: string }>
}

export interface Feed {
  notes: WireNote[]
  marks: Marks
  entities: Record<string, Omit<Entity, 'id'>>
  projects: string[]
  comments?: NoteComment[]
  delivery?: Record<string, NoteDelivery>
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
  const again = () => qc.invalidateQueries({ queryKey: KEY })
  const mark = useKeyedMutation({
    keyOf: (m: { item: string }) => m.item,
    mutationFn: (m: { item: string; kind: MarkKind; value: boolean | number | ''; version?: number }) =>
      postJson(`/api/notes/${m.item.split(':')[0]}/marks`, { item: m.item, kind: m.kind, value: m.value, version: m.version }),
    onSettled: again,
  })
  const archive = useKeyedMutation({
    keyOf: (a: { id: string }) => a.id,
    mutationFn: (a: { id: string; archived: boolean }) => postJson(`/api/notes/${a.id}/archive`, { archived: a.archived }),
    onSettled: again,
  })
  const comment = useKeyedMutation({
    keyOf: (m: NewNoteComment) => `${m.noteId}|${m.item || '__note__'}`,
    mutationFn: (m: NewNoteComment) => postJson<{ comment: NoteComment }>(`/api/notes/${encodeURIComponent(m.noteId)}/comments`, {
      item: m.item, section: m.section, text: m.text, request_id: m.requestId,
    }),
    onSuccess: ({ comment: saved }) => {
      qc.setQueriesData<Feed>({ queryKey: [...KEY, 'feed'] }, (feed) => {
        if (!feed?.notes.some((n) => n.id === saved.note_id) || feed.comments?.some((c) => c.id === saved.id)) return feed
        return { ...feed, comments: [...(feed.comments ?? []), saved] }
      })
      return again()
    },
  })
  return { mark, archive, comment }
}
