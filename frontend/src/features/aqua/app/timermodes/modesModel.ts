/**
 * The title row's timer modes (tk_79327ab4): the session-timer place shows
 * one of five modes (a window preference, `sessionTimerMode`) —
 *
 * - «Авто»: the health counter, work without a break (it always counts);
 * - «Таймер»: a countdown that calls when it ends;
 * - «Будильник»: a call at a set clock time;
 * - «Помодоро»: the health settings' pomodoro, work and rest in a cycle;
 *   its rest is the ordinary break.
 * - «Спорт»: quick exercise entry and today's totals, updated on write or focus.
 *
 * A timer and an alarm only remind: they never touch work time. Several
 * run at once; the chosen mode is drawn on top, the others in the
 * background. The server keeps the timer and the alarm (GET/POST
 * /api/time/reminders, timer/reminders.json). Only absolute moments are kept, and
 * what is left is worked out from them on every look, so a laptop that
 * slept or a window or server restarted finds an expired timer at once.
 */

import { useSyncExternalStore } from 'react'

import { getJson, postJson } from '../../../../lib/getJson'
import { MIN, SNOOZE_MIN, TIMER_DEFAULT_MIN, type Day, type HealthSettings } from '../health/healthModel'
import type { SessionTimerMode } from '../WindowSettings'

export type Mode = SessionTimerMode

export interface Modes {
  /** `end`: the moment it calls (ms), null while stopped; `min`: the length last set. */
  timer: { end: number | null; min: number; label: string }
  /** `at`: HH:MM; `next`: the moment it calls (ms), set when switched on. */
  alarm: { at: string; on: boolean; next: number | null; label: string }
}

export const MODES_DEFAULT: Modes = {
  timer: { end: null, min: TIMER_DEFAULT_MIN, label: '' },
  alarm: { at: '', on: false, next: null, label: '' },
}

/** The server's LABEL_MAX and its longest timer, in minutes (timereminders.py). */
export const LABEL_MAX = 80
export const TIMER_MAX_MIN = 1440
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/

/** A time as typed, made HH:MM (24 h): «930», «9:30», «09:30» → «09:30»; '' stays ''; anything else is null. */
export function typedTime(v: string): string | null {
  const s = v.trim()
  if (!s) return ''
  const m = /^(\d{1,2}):?(\d{2})$/.exec(s)
  const at = m ? `${m[1]!.padStart(2, '0')}:${m[2]}` : ''
  return HHMM.test(at) ? at : null
}

const moment = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? Math.round(v) : null)
const label = (v: unknown) => (typeof v === 'string' ? v.trim().slice(0, LABEL_MAX) : '')

/** Whatever the server sent, made whole (its own rules, timereminders.clean). */
export function cleanModes(v: unknown): Modes {
  const d = MODES_DEFAULT
  if (!v || typeof v !== 'object') return d
  const o = v as Partial<Record<keyof Modes, unknown>>
  const t = (o.timer && typeof o.timer === 'object' ? o.timer : {}) as Record<string, unknown>
  const a = (o.alarm && typeof o.alarm === 'object' ? o.alarm : {}) as Record<string, unknown>
  const at = typeof a.at === 'string' && HHMM.test(a.at) ? a.at : ''
  const on = a.on === true && !!at
  const min = typeof t.min === 'number' && t.min >= 1 && t.min <= TIMER_MAX_MIN ? Math.round(t.min) : d.timer.min
  return {
    timer: { end: moment(t.end), min, label: label(t.label) },
    alarm: { at, on, next: on ? moment(a.next) : null, label: label(a.label) },
  }
}

/* ------------------------------------------------------------ changes */

export const startTimer = (m: Modes, now: number, min: number, text = ''): Modes =>
  ({ ...m, timer: { end: now + min * MIN, min, label: label(text) } })

export const stopTimer = (m: Modes): Modes => ({ ...m, timer: { ...m.timer, end: null } })

/** The next moment the clock shows `at` (HH:MM): today if it is still ahead, else tomorrow. */
export function nextAlarm(at: string, now: number): number {
  const [h, mm] = at.split(':').map(Number)
  const d = new Date(now)
  d.setHours(h ?? 0, mm ?? 0, 0, 0)
  if (d.getTime() <= now) d.setDate(d.getDate() + 1)
  return d.getTime()
}

/** The alarm set: on, it calls at the next `at`; off, it keeps the time and the label. */
export function setAlarm(m: Modes, now: number, at: string, on: boolean, text = m.alarm.label): Modes {
  const ok = HHMM.test(at)
  const live = on && ok
  return { ...m, alarm: { at: ok ? at : '', on: live, next: live ? nextAlarm(at, now) : null, label: label(text) } }
}

/* ------------------------------------------------------------ what is left, what calls */

export const timerLeft = (m: Modes, now: number) => (m.timer.end === null ? null : m.timer.end - now)
export const alarmLeft = (m: Modes, now: number) => (m.alarm.on && m.alarm.next !== null ? m.alarm.next - now : null)

export type PomoPhase = { phase: 'off' } | { phase: 'work' | 'rest'; left: number }

/**
 * Where the pomodoro is: off; work (`left` ms until the work interval is
 * over, from the health counter's pomodoro minutes); rest (`left` until
 * the break under way has lasted the rest's minutes).
 */
export function pomoPhase(d: Pick<Day, 'pomo' | 'away'>, s: Pick<HealthSettings, 'on' | 'pomo'>, now: number): PomoPhase {
  if (!s.on || !s.pomo.on) return { phase: 'off' }
  if (d.away !== null) return { phase: 'rest', left: d.away + s.pomo.rest * MIN - now }
  return { phase: 'work', left: (s.pomo.work - d.pomo) * MIN }
}

export type CallKind = 'timer' | 'alarm' | 'pomo-work' | 'pomo-rest'
export interface Call { kind: CallKind; key: string; label: string; due: number }

/** `pomoQuiet`: a snoozed pomodoro call stays quiet until this moment. */
export function callsDue(m: Modes, now: number, pomo: PomoPhase, pomoQuiet = 0): Call[] {
  const out: Call[] = []
  if (m.timer.end !== null && m.timer.end <= now) out.push({ kind: 'timer', key: `timer:${m.timer.end}`, label: m.timer.label, due: m.timer.end })
  if (m.alarm.on && m.alarm.next !== null && m.alarm.next <= now) out.push({ kind: 'alarm', key: `alarm:${m.alarm.next}`, label: m.alarm.label, due: m.alarm.next })
  if (pomo.phase !== 'off' && pomo.left <= 0 && now >= pomoQuiet) {
    const kind = pomo.phase === 'work' ? 'pomo-work' : 'pomo-rest'
    out.push({ kind, key: kind, label: '', due: now + pomo.left })
  }
  return out
}

/**
 * How long until the calls can change, in ms, or null when nothing runs:
 * the nearest end of the timer, the alarm, the pomodoro's rest or its
 * snooze. The pomodoro's work ends by work minutes, not by the clock: the
 * health counter's own steps bring it.
 */
export function untilNextCall(m: Modes, now: number, pomo: PomoPhase, pomoQuiet = 0): number | null {
  const ahead = [m.timer.end, m.alarm.on ? m.alarm.next : null, pomo.phase === 'rest' ? now + pomo.left : null, pomoQuiet || null]
    .filter((x): x is number => x !== null && x > now)
  return ahead.length ? Math.min(...ahead) - now : null
}

/** The longest wait a browser timeout keeps (2^31 − 1 ms, about 24.8 days); a longer one fires at once. */
export const MAX_TIMEOUT_MS = 2 ** 31 - 1

/** The modes running now; the one chosen is drawn on top, the rest are the small mark. */
export function runningModes(m: Modes, pomo: PomoPhase): Mode[] {
  const out: Mode[] = []
  if (m.timer.end !== null) out.push('timer')
  if (m.alarm.on) out.push('alarm')
  if (pomo.phase !== 'off') out.push('pomo')
  return out
}

/**
 * How often the title row redraws the chosen mode: every second while it
 * shows seconds (a running timer, the pomodoro's rest), every minute while
 * it shows minutes (an alarm), never otherwise (Auto draws the health
 * label, which keeps its own clock; the pomodoro's work follows it too).
 */
export function tickOf(mode: Mode, m: Modes, pomo: PomoPhase): number | null {
  if (mode === 'timer' && m.timer.end !== null) return 1000
  if (mode === 'alarm' && m.alarm.on) return MIN
  if (mode === 'pomo' && pomo.phase === 'rest') return 1000
  return null
}

/** What a call's answer does to the pomodoro: the work's end starts the ordinary break; the rest's end ends it. */
export interface BreakOps { startBreak: () => void; finishBreak: () => void }

export interface Answered { m: Modes; pomoQuiet: number }

/**
 * «OK» or «+5 мин» on a call. OK: a timer stops, an alarm switches off, a
 * pomodoro moves to its next phase through the ordinary break. +5: it
 * calls again in five minutes.
 */
export function answer(m: Modes, call: Call, how: 'ok' | 'snooze', now: number, ops: BreakOps, pomoQuiet = 0): Answered {
  const later = now + SNOOZE_MIN * MIN
  if (call.kind === 'timer') return { m: how === 'ok' ? stopTimer(m) : { ...m, timer: { ...m.timer, end: later } }, pomoQuiet }
  if (call.kind === 'alarm') return { m: how === 'ok' ? { ...m, alarm: { ...m.alarm, on: false, next: null } } : { ...m, alarm: { ...m.alarm, next: later } }, pomoQuiet }
  if (how === 'snooze') return { m, pomoQuiet: later }
  if (call.kind === 'pomo-work') ops.startBreak()
  else ops.finishBreak()
  return { m, pomoQuiet: 0 }
}

/* ------------------------------------------------------------ the store */

export interface ModesState {
  m: Modes
  pomoQuiet: number
  /**
   * What became of the last change, said where it was made: `failed` it did
   * not reach the server and was taken back; `other` another window changed
   * it first and its state is shown. Cleared by the next change and by a
   * fresh read, as the window settings clear «Could not save settings.».
   */
  note: 'failed' | 'other' | null
}

let state: ModesState | null = null
let version = 0
const ls = new Set<() => void>()
const emit = () => { for (const l of ls) l() }
const sub = (l: () => void) => { ls.add(l); return () => { ls.delete(l) } }
const clock = { now: () => Date.now() }

function snap(): ModesState {
  if (!state) state = { m: MODES_DEFAULT, pomoQuiet: 0, note: null }
  return state
}

function put(p: Partial<ModesState>) { state = { ...snap(), ...p }; emit() }

export const useModes = () => useSyncExternalStore(sub, snap, snap)
export const getModes = () => snap()
export const modesNow = () => clock.now()

/** Tests: a clean store, their own clock, no audio context left from before. */
export function resetModesStore(now?: () => number) {
  state = null
  version = 0
  clock.now = now ?? (() => Date.now())
  audio = null
}

/* ------------------------------------------------------------ the server and the other windows */

const URL = '/api/time/reminders'
/** The other windows of this browser hear every change at once (as settings do, lib/settings.ts). */
export const REMINDERS_CHANNEL = 'sp-time-reminders'
/** The one window that sounds a call; the others wait their turn (navigator.locks, as uiPrefs uses them). */
const CALLER_LOCK = 'sp-time-reminders-caller'

/** A state from the server or another window. Every read or answer in flight is older: it is dropped. */
function adopt(got: unknown) {
  const m = cleanModes(got)
  // This window's own answer, echoed back (a channel hears its own window's other instances): nothing new, the note stays.
  if (JSON.stringify(m) === JSON.stringify(snap().m)) return
  version += 1
  put({ m, note: null })
}

function tell(m: Modes) {
  try {
    const channel = new BroadcastChannel(REMINDERS_CHANNEL)
    channel.postMessage(m)
    channel.close()
  } catch { /* the others read again on focus */ }
}

/** Hear the other windows' changes; returns the way to stop. */
export function listenToOtherWindows(): () => void {
  let channel: BroadcastChannel | null = null
  try {
    channel = new BroadcastChannel(REMINDERS_CHANNEL)
    channel.onmessage = (e: MessageEvent<unknown>) => adopt(e.data)
  } catch { /* no channel: focus and the call's own read keep this window right */ }
  return () => channel?.close()
}

/**
 * The sound's place: every window shows a call, one window sounds it.
 * `onChange(true)` runs when this window gets the place, `onChange(false)`
 * when another takes it. `claim()` takes it at once (a window coming into
 * view or focus: the one the operator looks at sounds); a hidden holder
 * loses it and queues again, so a window still sounds when all are hidden.
 * With no locks in this browser every window sounds.
 */
export function holdCaller(onChange: (held: boolean) => void): { claim: () => void; release: () => void } {
  const locks = (globalThis.navigator as Navigator | undefined)?.locks
  if (!locks) { onChange(true); return { claim: () => undefined, release: () => undefined } }
  let gen = 0
  let held = false
  let stopped = false
  let letGo: () => void = () => undefined
  const take = (steal: boolean) => {
    const mine = ++gen
    letGo()
    void locks.request(CALLER_LOCK, { steal }, () => {
      if (stopped || mine !== gen) return undefined   // a newer request of this window stands
      held = true
      onChange(true)
      return new Promise<void>((resolve) => { letGo = () => { held = false; resolve() } })
    }).catch(() => {
      // stolen by a window in view: wait for the place again
      if (stopped || mine !== gen) return
      held = false
      onChange(false)
      take(false)
    })
  }
  take(false)
  return {
    claim: () => { if (!held && !stopped) take(true) },
    release: () => { stopped = true; letGo() },
  }
}

/** Read the server's state. A read started before a local change is dropped: the change is newer. */
export async function loadModes(signal?: AbortSignal) {
  const v = version
  const got = await getJson<unknown>(URL, signal)
  if (v === version) put({ m: cleanModes(got), note: null })
}

/**
 * Change here at once, then on the server. Each changed part names the
 * moment it saw (the timer's end, the alarm's next); when another window
 * changed it meanwhile the server keeps its own and sends it back. Its
 * answer is the truth, and the other windows hear it.
 */
export function saveModes(next: Modes) {
  const prev = snap().m
  version += 1
  const v = version
  put({ m: next, note: null })
  const patch: Partial<Modes> & { seen?: { timer?: number | null; alarm?: number | null } } = {}
  const seen: { timer?: number | null; alarm?: number | null } = {}
  if (JSON.stringify(next.timer) !== JSON.stringify(prev.timer)) { patch.timer = next.timer; seen.timer = prev.timer.end }
  if (JSON.stringify(next.alarm) !== JSON.stringify(prev.alarm)) { patch.alarm = next.alarm; seen.alarm = prev.alarm.next }
  if (!patch.timer && !patch.alarm) return
  patch.seen = seen
  void postJson<unknown>(URL, patch).then((got) => {
    const m = cleanModes(got)
    // applied:false — another window changed it first: the server kept its state, shown here and said so.
    const lost = !!got && typeof got === 'object' && (got as { applied?: unknown }).applied === false
    if (v === version) put({ m, note: lost ? 'other' : null })
    tell(m)
  }, () => {
    // Not saved: the window shows what the server still holds, and says so.
    if (v === version) put({ m: prev, note: 'failed' })
  })
}

export const changeModes = (f: (m: Modes, now: number) => Modes) => saveModes(f(snap().m, clock.now()))

export function answerCall(call: Call, how: 'ok' | 'snooze', ops: BreakOps) {
  const s = snap()
  const got = answer(s.m, call, how, clock.now(), ops, s.pomoQuiet)
  if (got.pomoQuiet !== s.pomoQuiet) put({ pomoQuiet: got.pomoQuiet })
  if (got.m !== s.m) saveModes(got.m)
}

/* ------------------------------------------------------------ the sound */

/** The call's sound: two short tones, high then low (Hz, seconds). */
const BEEP = { tones: [880, 660], step: 0.18, length: 0.16, volume: 0.2, rise: 0.02, floor: 0.0001 } as const

/** One audio context for the window. A browser keeps it suspended until the window had a user gesture. */
let audio: AudioContext | null = null

function audioContext(): AudioContext | null {
  if (audio) return audio
  const Ctx = (globalThis as { AudioContext?: typeof AudioContext }).AudioContext
  if (!Ctx) return null
  try { audio = new Ctx() } catch { return null }
  return audio
}

function wake(ctx: AudioContext) {
  if (ctx.state === 'suspended') void ctx.resume().catch(() => undefined)
}

/**
 * Let the window play its call: on the first key or click it makes and
 * resumes the audio context, so a call later sounds. Returns the way to stop.
 */
export function unlockAudioOnGesture(): () => void {
  const events = ['pointerdown', 'keydown'] as const
  const stop = () => { for (const e of events) window.removeEventListener(e, unlock, true) }
  function unlock() {
    const ctx = audioContext()
    if (ctx) wake(ctx)
    stop()
  }
  for (const e of events) window.addEventListener(e, unlock, true)
  return stop
}

/**
 * A short two-tone beep through the Web Audio API. Where there is no audio,
 * or the window had no gesture yet and the browser holds the sound back,
 * nothing is heard and nothing is thrown: the notice shows all the same.
 */
export function beep() {
  const ctx = audioContext()
  if (!ctx) return
  try {
    wake(ctx)
    const t0 = ctx.currentTime
    BEEP.tones.forEach((hz, i) => {
      const osc = ctx.createOscillator()
      const gain = ctx.createGain()
      osc.frequency.value = hz
      const at = t0 + i * BEEP.step
      gain.gain.setValueAtTime(BEEP.floor, at)
      gain.gain.exponentialRampToValueAtTime(BEEP.volume, at + BEEP.rise)
      gain.gain.exponentialRampToValueAtTime(BEEP.floor, at + BEEP.length)
      osc.connect(gain).connect(ctx.destination)
      osc.start(at)
      osc.stop(at + BEEP.length)
    })
  } catch { /* no audio device */ }
}
