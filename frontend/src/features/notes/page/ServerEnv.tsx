/**
 * The Notes page's note env: chips from the feed's titles, the operator's
 * marks from the server with each new one shown at once and sent, pictures
 * served by id, an earlier version read on demand, and Archive in a note's
 * head. The task window draws its notes inside the same env. One task
 * opener serves every tk_ chip in it (../render/taskOpener).
 */

import { useCallback, useMemo, useRef, useState, type ReactNode } from 'react'
import { Archive, ArchiveRestore } from 'lucide-react'

import { Button } from '../../../components/primitives/Button'
import { fail } from '../../../lib/getJson'
import { t } from '../../../i18n/scope/notes'
import { NoteEnvProvider, type Marks, type NoteComment, type NoteEnv } from '../render/env'
import type { Note } from '../render/model'
import { TaskOpenerProvider } from '../render/taskOpener'
import { toNote, useNoteVersionText, useNoteWrites, type Feed, type WireNote } from './data'

const IMAGE = /^ni_[0-9a-f]{10}$/

function Picture({ src, alt, small }: { src: string; alt: string; small?: boolean }) {
  if (!IMAGE.test(src)) {
    // Only the note's own pictures are drawn: a path or an address in the text stays text.
    return <span className="block w-full rounded-input border border-dashed border-border-default bg-elevated text-10 font-mono text-tertiary p-6 truncate" title={alt}>{src}</span>
  }
  return (
    <img src={`/api/notes/images/${src}/file`} alt={alt} loading="lazy"
      className={`block w-full rounded-input border border-border-default bg-base object-contain ${small ? 'aspect-[16/10] object-cover' : 'max-h-[70vh]'}`} />
  )
}

function useVersion(note: Note, n: number | null): Note | undefined {
  const got = useNoteVersionText(note.id, n)
  return useMemo(() => (n != null && got.data ? toNote({ ...got.data, id: note.id }, got.data.body) : undefined), [got.data, n, note.id])
}

function useVersionMarks(note: Note, n: number | null): Marks | undefined {
  const got = useNoteVersionText(note.id, n)
  return n != null ? got.data?.marks : undefined
}

function useVersionComments(note: Note, n: number | null): NoteComment[] | undefined {
  const got = useNoteVersionText(note.id, n)
  return n != null ? got.data?.comments : undefined
}

function HeadTools({ note }: { note: Note }) {
  const { archive } = useNoteWrites()
  const archived = !!note.archivedAt
  return (
    <Button variant="ghost" size="sm" iconLeft={archived ? <ArchiveRestore size={12} aria-hidden /> : <Archive size={12} aria-hidden />}
      disabled={archive.isPendingFor(note.id)} title={archived ? t('Back among the notes') : t('Out of the feed; kept under Archived')}
      onClick={() => archive.mutate({ id: note.id, archived: !archived }, { onError: fail })}>
      {archived ? t('Restore') : t('Archive')}
    </Button>
  )
}

export function ServerNoteEnv({ feed, extraNote, children }: { feed: Feed | undefined; extraNote?: WireNote; children: ReactNode }) {
  const { mark, comment } = useNoteWrites()
  // A mark shows at once; the server's answer replaces it when the notes are read again.
  const [mine, setMine] = useState<Marks>({ ticks: {}, answers: {}, copied: {} })
  // Per-item sequence so an earlier failure cannot revert a newer optimistic click on the same item.
  const markSeq = useRef<Record<string, number>>({})
  // Hide stale server delivery receipts while an optimistic write (and its feed refetch) is in flight.
  const [dirtyDelivery, setDirtyDelivery] = useState<Record<string, number>>({})
  const beginDelivery = useCallback((noteId: string, itemKey: string) => {
    const key = `${noteId}|${itemKey}`
    setDirtyDelivery((d) => ({ ...d, [key]: (d[key] ?? 0) + 1 }))
    return () => setDirtyDelivery((d) => {
      const next = (d[key] ?? 1) - 1
      if (next > 0) return { ...d, [key]: next }
      const rest = { ...d }
      delete rest[key]
      return rest
    })
  }, [])
  // The feed's marks, and a note read on its own (direct ?note= or Control Center window) with its own.
  // When extraNote carries its own marks, strip that note's keys from a possibly older feed so cleared marks do not leak back.
  const fromFeed = feed?.marks
  const fromNote = extraNote?.marks
  const marks = useMemo<Marks>(() => {
    const prefix = fromNote && extraNote ? `${extraNote.id}:` : null
    const withoutNote = <T,>(map: Record<string, T> | undefined): Record<string, T> => {
      if (!map || !prefix) return map ?? {}
      const out: Record<string, T> = {}
      for (const [k, v] of Object.entries(map)) if (!k.startsWith(prefix)) out[k] = v
      return out
    }
    const answers = { ...withoutNote(fromFeed?.answers), ...(fromNote?.answers ?? {}), ...mine.answers }
    for (const [k, v] of Object.entries(answers)) if (v < 0) delete answers[k]
    return {
      ticks: { ...withoutNote(fromFeed?.ticks), ...(fromNote?.ticks ?? {}), ...mine.ticks }, answers,
      copied: { ...withoutNote(fromFeed?.copied), ...(fromNote?.copied ?? {}), ...mine.copied },
      earlier: [...(fromFeed?.earlier ?? []).filter((e) => e.note_id !== extraNote?.id), ...(fromNote?.earlier ?? [])],
    }
  }, [fromFeed, fromNote, extraNote, mine])
  const postComment = comment.mutateAsync
  const comments = useMemo<NoteEnv['comments']>(() => {
    const byNote = new Map<string, NoteComment[]>()
    for (const c of feed?.comments ?? []) {
      const thread = byNote.get(c.note_id)
      if (thread) thread.push(c)
      else byNote.set(c.note_id, [c])
    }
    if (extraNote) byNote.set(extraNote.id, extraNote.comments ?? [])
    const feedWritable = feed?.comments ? feed.notes.filter((n) => n.id !== extraNote?.id) : []
    const writable = new Set(
      [...feedWritable, ...(extraNote?.comments ? [extraNote] : [])].filter((n) => !n.archived_at).map((n) => n.id),
    )
    return {
      forNote: (id) => byNote.get(id) ?? [],
      canPost: (id) => writable.has(id),
      post: async (draft) => {
        const done = beginDelivery(draft.noteId, draft.item || '__note__')
        try {
          return await postComment(draft)
        } finally {
          done()
        }
      },
    }
  }, [beginDelivery, extraNote, feed?.comments, feed?.notes, postComment])
  // The version the operator sees: a mark is kept as made on it, whatever an agent wrote since.
  const versionOf = useMemo(() => {
    const by = new Map<string, number>()
    for (const n of feed?.notes ?? []) by.set(n.id, n.versions)
    if (extraNote) by.set(extraNote.id, extraNote.versions)
    return (item: string) => by.get(item.split(':')[0]!)
  }, [feed?.notes, extraNote])
  const env = useMemo<NoteEnv>(() => ({
    entity: (id) => { const e = feed?.entities[id]; return e ? { id, ...e } : undefined },
    marks,
    comments,
    tick: (item, on) => {
      const noteId = item.split(':')[0]!
      const done = beginDelivery(noteId, item)
      const seq = (markSeq.current[item] ?? 0) + 1
      markSeq.current[item] = seq
      setMine((m) => ({ ...m, ticks: { ...m.ticks, [item]: on } }))
      mark.mutate({ item, kind: 'tick', value: on, version: versionOf(item) }, {
        onError: (err) => {
          fail(err)
          if (markSeq.current[item] === seq) {
            setMine((m) => { const ticks = { ...m.ticks }; delete ticks[item]; return { ...m, ticks } })
          }
        },
        onSettled: done,
      })
    },
    answer: (item, option) => {
      const noteId = item.split(':')[0]!
      const done = beginDelivery(noteId, item)
      const seq = (markSeq.current[item] ?? 0) + 1
      markSeq.current[item] = seq
      setMine((m) => ({ ...m, answers: { ...m.answers, [item]: option ?? -1 } }))
      mark.mutate({ item, kind: 'answer', value: option ?? '', version: versionOf(item) }, {
        onError: (err) => {
          fail(err)
          if (markSeq.current[item] === seq) {
            setMine((m) => { const answers = { ...m.answers }; delete answers[item]; return { ...m, answers } })
          }
        },
        onSettled: done,
      })
    },
    copied: (item) => {
      setMine((m) => ({ ...m, copied: { ...m.copied, [item]: new Date().toISOString().slice(0, 19) } }))
      mark.mutate({ item, kind: 'copy', value: true, version: versionOf(item) }, { onError: fail })
    },
    Picture,
    pictureUrl: (src) => (IMAGE.test(src) ? `/api/notes/images/${src}/file` : null),
    now: () => new Date(),
    noteHref: (id) => `/notes?note=${id}`,
    useVersion,
    useVersionMarks,
    useVersionComments,
    HeadTools,
    delivery: (noteId, itemKey) => {
      if (dirtyDelivery[`${noteId}|${itemKey}`]) return []
      if (extraNote?.id === noteId) {
        if (extraNote.version != null && extraNote.version < extraNote.versions) return []
        return extraNote.delivery?.items?.[itemKey] ?? []
      }
      const d = feed?.delivery?.[noteId]
      return d?.items?.[itemKey] ?? []
    },
  }), [beginDelivery, dirtyDelivery, extraNote?.delivery, extraNote?.id, extraNote?.version, extraNote?.versions, feed?.delivery, feed?.entities, marks, mark, comments, versionOf])
  return <NoteEnvProvider value={env}><TaskOpenerProvider>{children}</TaskOpenerProvider></NoteEnvProvider>
}
