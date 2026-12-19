/**
 * Why an agent's tab stands still (backend stall.py): one short
 * amber word beside the agent's name — «no network», «sign-in», «question»,
 * «asleep», «not running» — and, on hover, what its screen shows, since when
 * and what to do. For «sign-in» and «question» the existing amber alert icon
 * stays on the left of the tab; for the other reasons the state dot does not
 * change. «No network» is one band over the whole window, not a word on every
 * tab. Used by the tab strip, the terminal list and the waiting count.
 */

import type { Ref } from 'react'
import { STATE_COLOR, terminalStateWord, type TermSession, type TermStall, type TermState } from '../../lib/terminal'
import { scoped } from '../../i18n'
import { t as tAqua } from '../../i18n/scope/aqua'
import { t } from '../../i18n/scope/system'
import { duration } from '../../utils/format'

const { t: tMsg } = scoped('messages')

export const OFFLINE_BAND_HEIGHT = 28

type Code = TermStall['code']

export const STALL_WORD: Record<Code, string> = {
  get not_running() { return t('not running') },
  get signin() { return t('sign-in') },
  get question() { return t('question') },
  get offline() { return t('no network') },
  get draft_stuck() { return t('draft') },
  get asleep() { return t('asleep') },
}

const TODO: Record<Code, () => string> = {
  not_running: () => t('Resume the chat in its tab.'),
  signin: () => t('Sign in in its tab.'),
  question: () => t('Answer it in its tab.'),
  offline: () => t('Check the network; the agents go on when it is back.'),
  draft_stuck: () => t('Send or clear the draft in its tab.'),
  asleep: () => t('Wake it with a line in its tab.'),
}

const WHAT: Record<Code, () => string> = {
  not_running: () => t('Its program is not running: a shell is in front.'),
  signin: () => t('Its program shows its sign-in screen.'),
  question: () => t('Its program asks a question of its own.'),
  offline: () => t('The server has had no network.'),
  draft_stuck: () => t('A draft in its input line could not be moved automatically.'),
  asleep: () => t('Its turn is over and nothing it started still runs.'),
}

/** Elapsed time since an ISO stamp, via the shared duration formatter. */
export function stallFor(since: string, now: Date = new Date()): string {
  const at = Date.parse(since)
  if (Number.isNaN(at)) return ''
  return duration(Math.max(0, (now.getTime() - at) / 1000))
}

/** Whether a tab shows the amber alert icon instead of the state dot:
 *  kept for «sign-in» and «question» (operator decision, 17 Dec); plain dot for other stalls. */
export function showsAlertIcon(
  s: Pick<TermSession, 'stall' | 'startup_question' | 'agent_permission'>,
): boolean {
  if (s.stall) return s.stall.code === 'signin' || s.stall.code === 'question'
  return !!(s.startup_question || s.agent_permission)
}

/** Existing human phrases from master for each structured question kind (never echo raw keys). */
const QUESTION_WHAT: Record<string, () => string> = {
  update: () => tAqua('Waiting for an update decision'),
  trust: () => tAqua('Waiting for a trust decision'),
  login: () => tAqua('Waiting for sign-in'),
  survey: () => tAqua('agy is waiting for a survey answer'),
  permission: () => tMsg('The agent is waiting for operator permission.'),
  action: () => tMsg('The agent is waiting for action in agy.'),
}

/** The hover line: what is on the screen, since when, what to do. */
export function stallLine(stall: TermStall, now: Date = new Date()): string {
  const asleep = stall.code === 'asleep'
    ? (stall.why === 'background_ended' ? t('The background work it waited for ended.') : t('A message waits for it.'))
    : ''
  let what = WHAT[stall.code]()
  let screenText = stall.screen
  if (stall.code === 'question') {
    if (stall.question) {
      // Structured payload: stall.question is the kind; stall.screen is always real screen text
      // (even if the command literally equals a key name like «update» or «action»).
      if (Object.hasOwn(QUESTION_WHAT, stall.question)) what = QUESTION_WHAT[stall.question]!()
    } else if (screenText && Object.hasOwn(QUESTION_WHAT, screenText)) {
      // Legacy payload without stall.question: stall.screen carried a raw key.
      what = QUESTION_WHAT[screenText]!()
      screenText = ''
    }
  }
  const head = what && !/[.!?]$/.test(what) ? `${what}.` : what
  const since = Number.isNaN(Date.parse(stall.since)) ? '' : t('For {time}.', { time: stallFor(stall.since, now) })
  return [head, asleep, screenText, since, TODO[stall.code]()].filter(Boolean).join(' ')
}

/** The word on a tab or a list row; nothing for «no network» (the band says it) or no stall. */
export function StallWord({ s, long = false }: { s: Pick<TermSession, 'stall'>; long?: boolean }) {
  const stall = s.stall
  if (!stall || stall.code === 'offline') return null
  const word = STALL_WORD[stall.code]
  const time = long ? stallFor(stall.since) : ''
  return (
    <span data-stall={stall.code} className="shrink-0 text-10 font-medium" style={{ color: 'var(--status-amber)' }}
      title={stallLine(stall)}>
      {time ? `${word} · ${time}` : word}
    </span>
  )
}

/** Does this terminal count in «waiting for you»: ordinary waiting for the operator, or its
 *  program waits for sign-in or an answer to its own question. «no network», «asleep» and
 *  «not running» are stall reasons, not waiting for the operator's answer. */
export function waitsForYou(s: { state: TermSession['state'] | 'asleep'; stall?: TermStall; asleep?: boolean }): boolean {
  if (s.asleep || s.state === 'asleep') return false
  const code = s.stall?.code
  if (code === 'signin' || code === 'question') return true
  if (code === 'offline' || code === 'asleep' || code === 'not_running' || code === 'draft_stuck') return false
  return s.state === 'waiting'
}

/** Single display label for a terminal's state everywhere outside Aqua tabs:
 *  uses the stall reason when stalled for a non-waiting reason, never «your turn». */
export function terminalStateLabel(s: Pick<TermSession, 'state' | 'starting' | 'stall'>): string {
  if (s.stall && !waitsForYou(s)) return STALL_WORD[s.stall.code]
  return terminalStateWord(s.state, s.starting)
}

/** Visual dot appearance derived from the same state+stall rule as waitsForYou / stateBucketOf:
 *  - offline / not_running / asleep never pulse and never wear the working or waiting colour;
 *  - signin / question match waiting (amber, same as the tab alert icon);
 *  - unstalled states keep their normal STATE_COLOR and pulse rule. */
export function terminalDotAppearance(
  s: { state: TermState | 'asleep'; starting?: boolean; stall?: TermStall; asleep?: boolean },
): { color: string; pulse: boolean; ring: boolean; active: boolean } {
  if (s.asleep || s.state === 'asleep') {
    return { color: 'var(--text-tertiary)', pulse: false, ring: false, active: false }
  }
  const code = s.stall?.code
  if (code === 'offline' || code === 'not_running' || code === 'asleep' || code === 'draft_stuck') {
    return { color: 'var(--text-tertiary)', pulse: false, ring: false, active: false }
  }
  if (code === 'signin' || code === 'question') {
    return { color: STATE_COLOR.waiting, pulse: true, ring: false, active: false }
  }
  const state: TermState = s.state
  return {
    color: STATE_COLOR[state],
    pulse: state === 'working' || state === 'waiting',
    ring: state === 'shell',
    active: state === 'working',
  }
}

/** The one band over the window when the server has no network. */
export function OfflineBand({ downSince, standing, bandRef }: { downSince: string | null | undefined; standing: number; bandRef?: Ref<HTMLDivElement> }) {
  if (!downSince) return null
  const at = new Date(downSince)
  const clock = Number.isNaN(at.getTime()) ? '' : at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  return (
    <div ref={bandRef} role="status" data-stall-band className="shrink-0 flex items-center px-12 py-4 text-12 font-medium whitespace-nowrap overflow-hidden text-ellipsis"
      style={{ minHeight: OFFLINE_BAND_HEIGHT, background: 'var(--bg-surface)', color: 'var(--status-amber)', borderBottom: '1px solid var(--border-default)' }}>
      {t('No network since {time} · {n} agents stand still', { time: clock, n: standing })}
    </div>
  )
}
