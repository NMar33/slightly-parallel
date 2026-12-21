/**
 * What a drawn note needs from the page around it: the live title and
 * status of an id it names, the operator's marks and the acts that change
 * them, how a picture is drawn, what "now" is, where a note's page is and
 * how an earlier version is read. The Notes page gives the server's; the
 * design round gives its mock. Without a provider a note still draws, with
 * no chips' titles and marks that stay where they are.
 */

import { createContext, useContext, type ComponentType, type ReactNode } from 'react'

import { t } from '../../../i18n/scope/notes'
import { allBlocks, type Note } from './model'

export interface Entity {
  id: string; title: string; status: string; project: string
  review?: import('../../project/kanban/reviewActions').ReviewStamp
}

/** The operator's marks on notes, by item id (`nt_…:k:<hash>`): ticks, answers (the option's index), copies (when). */
export interface Marks {
  ticks: Record<string, boolean>
  answers: Record<string, number>
  copied: Record<string, string>
  /** Acts on a question or line a later version no longer has (backend notecarry.py): shown as answers to that version. */
  earlier?: EarlierMark[]
}

/** An answer or a tick left on an earlier version, with the question (or line) as it read there. */
export type EarlierMark = { note_id: string; item: string; version: number; section: string; at: string } & (
  | { kind: 'answer'; question: string; options: string[]; value: number; answer: { number: number; option: string } }
  | { kind: 'tick'; text: string; value: boolean }
)

export const NO_MARKS: Marks = { ticks: {}, answers: {}, copied: {} }

export interface NoteComment {
  id: string
  note_id: string
  item: string | null
  text: string
  at: string
  version: number
  section: string
  label: string
  /** The item it was written on, when a later version carries it to another (backend notecarry.py). */
  item_was?: string
  /** The version it stands on when no later version carries its item: shown among the comments from earlier versions only. */
  earlier_version?: number
}

export interface NewNoteComment {
  noteId: string
  item: string | null
  section?: string
  text: string
  requestId: string
}

export interface NoteDeliveryEntry {
  chat: string
  state: 'pending' | 'sent' | 'received' | 'read'
  at: string
  msg_id: string
}

export interface NoteDelivery {
  subscribers: string[]
  items: Record<string, NoteDeliveryEntry[]>
}

export interface NoteEnv {
  entity: (id: string) => Entity | undefined
  marks: Marks
  tick: (item: string, on: boolean) => void
  answer: (item: string, option: number | null) => void
  copied: (item: string) => void
  comments?: {
    forNote: (noteId: string) => NoteComment[]
    canPost: (noteId: string) => boolean
    post: (comment: NewNoteComment) => Promise<unknown>
  }
  /** In an earlier version, show only comments made by that point. */
  commentVersion?: number
  /** A picture by its src (`ni_…` on the page; `shot:…` in the mock). */
  Picture: ComponentType<{ src: string; alt: string; small?: boolean }>
  /** The address of a picture to open large, or null where it has none (the mock). */
  pictureUrl?: (src: string) => string | null
  now: () => Date
  /** The link to a note on the Notes page. */
  noteHref: (id: string) => string
  /** Marks are shown, not changed (an earlier version). */
  readOnly?: boolean
  /** An earlier version of a note, parsed; undefined while loading or where there are none to read (the mock). */
  useVersion: (note: Note, n: number | null) => Note | undefined
  /** The marks an earlier version was read with: the acts made on its own items, as recorded. Left out, the current marks show. */
  useVersionMarks?: (note: Note, n: number | null) => Marks | undefined
  /** The comments as an earlier version was read: each on its item there. Left out, the current threads show. */
  useVersionComments?: (note: Note, n: number | null) => NoteComment[] | undefined
  /** Beside the version switch in a note's head: the page's acts on a note. */
  HeadTools?: ComponentType<{ note: Note }>
  /** Live delivery state for a note's block or whole-note comment (from msgledger). */
  delivery?: (noteId: string, itemKey: string) => NoteDeliveryEntry[]
}

function Plain({ src, alt }: { src: string; alt: string }) {
  return <span className="block aspect-[16/10] w-full rounded-input border border-border-default bg-elevated text-10 font-mono text-tertiary p-6 truncate" title={alt}>{src}</span>
}

const noop = () => undefined
export const BARE_ENV: NoteEnv = {
  entity: () => undefined, marks: NO_MARKS, tick: noop, answer: noop, copied: noop, Picture: Plain,
  now: () => new Date(), noteHref: (id) => `/notes?note=${id}`, useVersion: () => undefined,
}

const Ctx = createContext<NoteEnv>(BARE_ENV)

export function NoteEnvProvider({ value, children }: { value: NoteEnv; children: ReactNode }) {
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useNoteEnv(): NoteEnv { return useContext(Ctx) }
export function useMarks(): Marks { return useContext(Ctx).marks }

export const isTicked = (m: Marks, id: string, initial: boolean) => m.ticks[id] ?? initial

/** What in a note still waits on the operator: unticked items, unanswered choices, paste blocks not yet copied. */
export interface Open { toTick: number; ticked: number; toAnswer: number; answered: number; toCopy: number; copies: number }

export function openOf(note: Note, m: Marks): Open {
  const o: Open = { toTick: 0, ticked: 0, toAnswer: 0, answered: 0, toCopy: 0, copies: 0 }
  for (const { block: b } of allBlocks(note)) {
    if (b.type === 'check') for (const it of b.items) { if (isTicked(m, it.id, it.done)) o.ticked++; else o.toTick++ }
    if (b.type === 'choice') { if (m.answers[b.id] != null) o.answered++; else o.toAnswer++ }
    if (b.type === 'copy') { o.copies++; if (note.kind === 'paste' && !m.copied[b.id]) o.toCopy++ }
  }
  return o
}

/** Waits on the operator: something to tick, answer, or (a paste note) to copy. */
export const needsYou = (o: Open) => o.toTick + o.toAnswer + o.toCopy > 0

function deliveryTime(at: string): string {
  return at && at.length >= 16 ? at.slice(11, 16) : ''
}

function deliveryPhrase(entry: NoteDeliveryEntry): string {
  const time = deliveryTime(entry.at)
  if (entry.state === 'pending') return t('Summary for {who} 10 seconds after leaving the note, within 7 minutes of your last reply', { who: entry.chat })
  if (entry.state === 'read') return time ? t('{who} read, {time}', { who: entry.chat, time }) : t('{who} read', { who: entry.chat })
  if (entry.state === 'received') return time ? t('{who} received, {time}', { who: entry.chat, time }) : t('{who} received', { who: entry.chat })
  return time ? t('Sent to {who}, {time}', { who: entry.chat, time }) : t('Sent to {who}', { who: entry.chat })
}

const DELIVERY_DOT: Record<NoteDeliveryEntry['state'], string> = {
  pending: 'bg-status-amber',
  sent: 'bg-tertiary',
  received: 'bg-brand',
  read: 'bg-status-green',
}

/** Honest delivery status line under a note block or whole-note comment, read from msgledger. */
export function DeliveryLine({ noteId, itemKey }: { noteId: string; itemKey: string }) {
  const env = useNoteEnv()
  const rows = env.delivery?.(noteId, itemKey) ?? []
  if (!rows.length) return null
  const primary = rows[0]!
  return (
    <span data-delivery={primary.state} className="inline-flex items-center gap-6 flex-wrap text-11 font-mono text-tertiary">
      <span className={`inline-block h-[6px] w-[6px] rounded-full shrink-0 ${DELIVERY_DOT[primary.state]}`} aria-hidden />
      <span>{rows.map(deliveryPhrase).join(' · ')}</span>
    </span>
  )
}
