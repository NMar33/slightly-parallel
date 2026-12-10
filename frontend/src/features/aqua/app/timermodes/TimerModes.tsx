/**
 * The title row's timer modes in the terminal window (tk_79327ab4), drawn
 * with the health parts (the label, the day's card, the break's notice).
 *
 * - TimerSlot: the third square of the title row, after the clock and the
 *   time square and drawn like them: the mode's sign and value on top,
 *   what comes next under it (Auto: the next zone or reminder; Timer: its
 *   label or end; Alarm: the time left; Pomodoro: the phase). Its card is
 *   the title row's shared one (TitlePopover); another mode running lights
 *   the square. It keeps its own clock, so a tick redraws only itself.
 * - The card: the five modes as a radiogroup and the chosen mode's
 *   controls (Auto: the day's health, the card a click on the health
 *   label used to open; timer: minutes, label, start/stop; alarm: HH:MM,
 *   label, on/off; pomodoro: start/stop and its settings).
 * - TimerCalls: the layer over the terminal that reads the server's state
 *   and calls — a notice with «OK» and «+5 мин», and a short sound unless
 *   the window settings switch it off. It wakes only when something is due.
 *
 * Like the health label, nothing here takes the keyboard from the terminal.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { Activity, AlarmClock, Dumbbell, Hourglass, Settings2, Timer, type LucideIcon } from 'lucide-react'
import { SportEntryForm } from '../../../sport/SportEntryForm'
import { exerciseName, holdTime, pretty, unitsToday, useSport, type SportDay } from '../../../sport/sportModel'

import { Segmented } from '../../../../components/Segmented'
import { t } from '../../../../i18n/scope/aqua'
import { BTN, FIELD, HealthDay, HealthTitle, durOf, NUM_WIDTH, LABEL_INK, Notice, NoteField, Num, TITLE_LABEL, aheadWord, healthInk, keepFocus, titleLabelStyle } from '../health/Health'
import {
  MIN, SNOOZE_MIN, TIMER_QUICK_MIN, aheadOf, clockOf, dueOf, zoneOf, type HealthState, type Zone, finishBreak, getHealth, leftOf, openUi, setHealthSettings, startBreak, startPomo, timeOfDay, useHealth,
} from '../health/healthModel'
import { SESSION_TIMER_MODES, readPreferences, useWindowPreferences } from '../WindowSettings'
import { SquareLines, TITLE_SQUARE, TitlePopover } from '../parts'
import { claimTitleCard } from '../titleCard'
import {
  LABEL_MAX, MAX_TIMEOUT_MS, TIMER_MAX_MIN, alarmLeft, answerCall, beep, callsDue, changeModes, getModes, holdCaller,
  listenToOtherWindows, loadModes, modesNow, pomoPhase, runningModes, setAlarm, startTimer, stopTimer, tickOf,
  timerLeft, typedTime, unlockAudioOnGesture, untilNextCall, useModes,
  type Call, type Mode, type Modes, type PomoPhase,
} from './modesModel'

const modeWord = (m: Mode): string => ({ auto: t('Auto'), timer: t('Timer'), alarm: t('Alarm'), pomo: t('Pomodoro'), sport: t('Sport') })[m]

const SOLID = 'aq-btn solid !h-[22px] text-11'

/** The pomodoro as the health store has it at `now`. */
function usePomo(now: number): PomoPhase {
  const h = useHealth()
  return pomoPhase(h.d, h.s, now)
}

/** `now`, moved on every `ms` while `ms` is set; still otherwise. */
function useClock(ms: number | null) {
  const [now, setNow] = useState(modesNow)
  useEffect(() => {
    setNow(modesNow())
    if (ms === null) return
    const id = window.setInterval(() => setNow(modesNow()), ms)
    return () => window.clearInterval(id)
  }, [ms])
  return now
}

/* ------------------------------------------------------------ the title row */

/**
 * What the modes square says in each mode: its sign, a value on top, and
 * under it in words what comes next; the words are cut to the square's
 * widest and said in full in its name and tooltip.
 */
interface Face {
  Icon: LucideIcon; top: string; small?: string; description?: string; spoken: string; ink: string; due?: boolean; zone?: Zone | 'break'
}

function sportFace(sport?: SportDay): Face {
  if (!sport) return { Icon: Dumbbell, top: '—', spoken: t('Sport'), ink: LABEL_INK }
  const definitions = new Map(sport.exercises.map(ex => [ex.id, ex]))
  const numbers: string[] = []
  const named: string[] = []
  // The journal sends today's groups newest first, even when two share a timestamp.
  for (const entry of sport.entries) {
    const ex = definitions.get(entry.exercise)
    if (!ex) continue
    const sum = entry.sets.reduce((a, b) => a + b, 0)
    const value = ex.input_kind === 'duration' ? holdTime(sum) : pretty(sum)
    numbers.push(value)
    named.push(`${exerciseName(ex)} ${ex.input_kind === 'distance_time' ? t('{n} km', { n: value }) : value}`)
  }
  const top = unitsToday(sport)
  return { Icon: Dumbbell, top, small: numbers.join(' · ') || t('No sets today'), description: named.join(', ') || undefined,
    spoken: t('{n} activity units', { n: top }), ink: LABEL_INK }
}

function faceOf(mode: Mode, m: Modes, pomo: PomoPhase, now: number, h: HealthState): Face {
  // A sign in every mode; on top the value (countdowns m:ss, spans h:mm), under it in words what comes next.
  if (mode === 'timer') {
    const left = timerLeft(m, now)
    const label = m.timer.label || undefined
    if (left === null) return { Icon: Timer, top: leftOf(m.timer.min * MIN), small: label, spoken: t('{n} min', { n: m.timer.min }), ink: LABEL_INK }
    const top = leftOf(left)
    return { Icon: Timer, top, small: label ?? t('until {t}', { t: timeOfDay(m.timer.end!) }), spoken: t('{t} left', { t: top }), ink: left <= 0 ? 'var(--brand)' : LABEL_INK, due: left <= 0 }
  }
  if (mode === 'alarm') {
    const left = alarmLeft(m, now)
    const top = m.alarm.at || '--:--'
    const small = left === null ? t('off') : t('in {left}', { left: durOf(Math.ceil(Math.max(0, left) / MIN)) })
    const due = left !== null && left <= 0
    return { Icon: AlarmClock, top, small, spoken: top, ink: due ? 'var(--brand)' : LABEL_INK, due }
  }
  if (mode === 'pomo') {
    // Off, the work length it would run, muted, and «off» under it.
    if (pomo.phase === 'off') return { Icon: Hourglass, top: leftOf(h.s.pomo.work * MIN), small: t('off'), spoken: t('{w} min work, {r} min rest', { w: h.s.pomo.work, r: h.s.pomo.rest }), ink: LABEL_INK }
    // Work moves with the health counter, a whole minute at a time: shown in whole minutes, not pretending to seconds. Rest ticks each second.
    const top = pomo.phase === 'work' ? leftOf(Math.ceil(pomo.left / MIN) * MIN) : leftOf(pomo.left)
    return { Icon: Hourglass, top, small: pomo.phase === 'work' ? t('work') : t('rest'), spoken: t('{t} left', { t: top }), ink: pomo.left <= 0 ? 'var(--brand)' : LABEL_INK, due: pomo.left <= 0 }
  }
  if (!h.s.on) return { Icon: Activity, top: '—', spoken: t('Health and time is off in the settings.'), ink: LABEL_INK }
  const zone = zoneOf(h.d.run, h.s)
  const away = h.d.away
  // The counter is coloured as the health label always was: muted in green, the zone's colour once it is reached.
  const ink = healthInk(zone, away, dueOf(h.d, h.s, h.now))
  if (away !== null) {
    const top = clockOf(Math.max(0, h.now - away) / MIN)
    return { Icon: Activity, top, small: t('break'), spoken: `${t('On a break')}: ${top}`, ink, zone: 'break' }
  }
  // Under it, muted, what the counter reaches next: the next zone, or a reminder if it comes sooner.
  const ahead = aheadOf(h.d, h.s)
  return { Icon: Activity, top: clockOf(h.d.run), small: ahead ? aheadWord(ahead) : undefined, spoken: t('{t} without a break', { t: clockOf(h.d.run) }), ink, zone }
}

/**
 * The session timer's square, after the time square and drawn like the
 * clock: the mode's sign and value on top, what comes next in words under it.
 * Another mode running in the background gives it the pale pressed look. Its
 * card is the modes card, which says what else runs in the background.
 * Folded, the row shows the value only, at the square's place. Clicks
 * leave the keyboard with the terminal.
 */
export function TimerSlot({ folded, project = '' }: { folded: boolean; project?: string }) {
  const { m } = useModes()
  const { prefs, update } = useWindowPreferences()
  const mode = prefs.sessionTimerMode
  const h = useHealth()
  // The tick follows what is shown; the pomodoro's phase is read at the moment of the tick.
  const now = useClock(tickOf(mode, m, pomoPhase(h.d, h.s, modesNow())))
  const pomo = pomoPhase(h.d, h.s, now)
  const running = runningModes(m, pomo)
  const others = running.filter((x) => x !== mode)
  const alsoLine = alsoRunning(others)
  const sport = useSport(mode === 'sport')
  const recorded = useMemo(() => sportFace(sport.data), [sport.data])
  const face = mode === 'sport' ? recorded : faceOf(mode, m, pomo, now, h)

  if (folded) {
    // The folded row unfolds on a click: here the value only shows.
    return (
      <span className="relative inline-flex items-center gap-2" data-nodrag data-timer-modes={mode}>
        {mode === 'auto' ? <HealthTitle folded />
          : <span data-timer-modes-value={face.due ? 'due' : 'shown'} className={TITLE_LABEL} style={titleLabelStyle(true, face.ink)}>{face.top}</span>}
      </span>
    )
  }
  const label = [`${modeWord(mode)}, ${face.spoken}`, face.description ?? face.small].filter(Boolean).join(', ') + (alsoLine ? `; ${alsoLine}` : '')
  return (
    <TitlePopover label={t('Title-row timer')} hover wide className="text-secondary" data-timer-modes={mode} control={(open, toggle) => (
      <button type="button" data-nodrag data-title-control data-timer-modes-switch data-square-words className={`${TITLE_SQUARE} flex-col justify-center`}
        data-on={others.length > 0} data-health-zone={face.zone} aria-expanded={open} aria-label={label} title={label}
        // pointerdown stays here: the title row drags the window
        onPointerDown={(e) => e.stopPropagation()} onMouseDown={keepFocus} onClick={toggle}>
        <SquareLines small={face.small}
          top={<span data-timer-modes-value={face.due ? 'due' : 'shown'} className="inline-flex items-center gap-2" style={{ color: face.ink }}><face.Icon size={8} strokeWidth={2} aria-hidden />{face.top}</span>} />
      </button>
    )}>
      {() => <ModesCard mode={mode} onMode={(sessionTimerMode) => update({ sessionTimerMode })} m={m} now={now} pomo={pomo} alsoLine={alsoLine} project={project}
        sport={sport.data} recorded={recorded} sportError={sport.isError} />}
    </TitlePopover>
  )
}

/** «ещё идёт: Таймер, Будильник», or nothing. */
const alsoRunning = (others: Mode[]) => (others.length ? t('also running: {list}', { list: others.map(modeWord).join(', ') }) : undefined)

/* ------------------------------------------------------------ the card */

/** The health settings take the title row's place: the open card closes. */
const openHealthSettings = () => { claimTitleCard('health-settings'); openUi({ settings: true }) }

/** The card's body, inside the title row's shared card (TitlePopover). */
function ModesCard({ mode, onMode, m, now, pomo, alsoLine, project, sport, recorded, sportError }: { mode: Mode; onMode: (m: Mode) => void; m: Modes; now: number; pomo: PomoPhase; alsoLine?: string; project: string; sport?: SportDay; recorded: Face; sportError: boolean }) {
  return (
    <>
      <b>{t('Title-row timer')}</b>
      <Segmented label={t('Shown in the title row')} shape="pill" height={20} value={mode} onChange={onMode} className="min-w-0 justify-between [&_button]:px-4"
        options={SESSION_TIMER_MODES.map((x) => [x, modeWord(x)] as const)} />
      {alsoLine && <span className="text-10 aq-ink3" data-timer-modes-running>{alsoLine}</span>}
      {mode === 'auto' && <HealthDay project={project} onSettings={openHealthSettings} />}
      {mode === 'timer' && <TimerPart m={m} now={now} />}
      {mode === 'alarm' && <AlarmPart m={m} now={now} />}
      {mode === 'pomo' && <PomoPart pomo={pomo} />}
      {mode === 'sport' && <>
        {sport && <><SportEntryForm compact data={sport} /><span className="text-11 aq-ink2" title={recorded.description}>{recorded.spoken}
          {recorded.description && <> · <span aria-hidden>{recorded.small}</span><span className="sr-only">{recorded.description}</span></>}</span></>}
        {sportError && <span role="alert">{t('Could not load exercises.')}</span>}
        {!sport && !sportError && <span role="status">{t('Loading…')}</span>}
      </>}
    </>
  )
}

/**
 * A text field of the card: saved when it is left (blur, Enter) and when
 * the card closes with it still changed (Escape, a click outside) — one
 * rule for the timer's label, the alarm's time and the alarm's label. A
 * value `valid` refuses does not leave the field: it goes back to the last
 * saved one, as a number field (Num) keeps only numbers in its range.
 */
function useField(stored: string, save: (v: string) => void, valid: (v: string) => boolean = () => true) {
  const [value, set] = useState(stored)
  const latest = useRef({ value, stored, save, valid })
  useEffect(() => { latest.current = { value, stored, save, valid } })
  const commit = useCallback(() => {
    const l = latest.current
    if (l.value === l.stored) return
    if (l.valid(l.value)) l.save(l.value)
    else set(l.stored)
  }, [])
  useEffect(() => commit, [commit])
  return {
    value, set, commit,
    props: { value, onBlur: commit, onKeyDown: (e: KeyboardEvent) => { if (e.key === 'Enter') commit() } },
  }
}

/** A change the server did not take, or another window's that came first: said where it was made (as the window settings say a failed save). */
function SaveFailed() {
  const { note } = useModes()
  if (!note) return null
  return (
    <p role="alert" className="m-0 text-11" data-timer-save-failed={note}>
      {note === 'failed' ? t('Could not save: the timer and alarm are as they were.') : t('Changed in another window: showing its state.')}
    </p>
  )
}

function TimerPart({ m, now }: { m: Modes; now: number }) {
  const [min, setMin] = useState(m.timer.min)
  const label = useField(m.timer.label, (v) => changeModes((x) => ({ ...x, timer: { ...x.timer, label: v } })))
  const left = timerLeft(m, now)
  if (left !== null) {
    return (
      <div className="flex flex-col gap-6" data-timer-modes-part="timer">
        <div className="flex items-baseline gap-8">
          <span className="font-mono tabular-nums text-[22px] leading-[26px]" data-timer-left>{leftOf(left)}</span>
          <span className="text-11 aq-ink3 truncate">{m.timer.label || t('{n} min', { n: m.timer.min })} · {t('until {t}', { t: timeOfDay(m.timer.end!) })}</span>
        </div>
        <span><button type="button" className={BTN} data-timer-stop onClick={() => changeModes(stopTimer)}>{t('Stop')}</button></span>
        <span className="text-10 aq-ink3">{t('A timer only reminds: work time goes on.')}</span>
        <SaveFailed />
      </div>
    )
  }
  const quick = TIMER_QUICK_MIN.find((q) => q === min)
  return (
    <form className="flex flex-col gap-6" data-timer-modes-part="timer" onSubmit={(e) => { e.preventDefault(); changeModes((x, n) => startTimer(x, n, min, label.value)) }}>
      {/* the quick lengths and the number wrap in the card's width */}
      <div className="flex flex-wrap items-center gap-6">
        <Segmented label={t('Minutes')} shape="pill" height={20} value={quick === undefined ? '' : String(quick)} onChange={(v) => setMin(Number(v))}
          options={TIMER_QUICK_MIN.map((q) => [String(q), t('{n} min', { n: q })] as const)} />
        {/* the unit after the field, as the health settings' reminder fields carry it */}
        <span className="inline-flex items-center gap-4 whitespace-nowrap"><Num label={t('Minutes')} value={min} max={TIMER_MAX_MIN} onChange={setMin} /> {t('min')}</span>
      </div>
      <NoteField {...label.props} maxLength={LABEL_MAX} placeholder={t('Label, if you like: «tea»')} aria-label={t('Label')} data-timer-label
        onChange={(e) => label.set(e.target.value)} />
      <span><button type="submit" className={SOLID} data-timer-start>{t('Start')}</button></span>
      <SaveFailed />
    </form>
  )
}

function AlarmPart({ m, now }: { m: Modes; now: number }) {
  // A time is typed as HH:MM (24 h, «930» will do); what is not a time is marked while typed and, left, goes back to the saved time.
  const at = useField(m.alarm.at, (v) => {
    const time = typedTime(v)
    if (time !== null) changeModes((x, n) => setAlarm(x, n, time, x.alarm.on, x.alarm.label))
  }, (v) => typedTime(v) !== null)
  const invalid = typedTime(at.value) === null
  const label = useField(m.alarm.label, (v) => changeModes((x) => ({ ...x, alarm: { ...x.alarm, label: v } })))
  const left = alarmLeft(m, now)
  const turn = (on: boolean) => changeModes((x, n) => setAlarm(x, n, typedTime(at.value) ?? x.alarm.at, on, label.value))
  return (
    <div className="flex flex-col gap-6" data-timer-modes-part="alarm">
      <div className="flex items-center gap-6">
        <input type="text" inputMode="numeric" maxLength={5} placeholder={t('HH:MM')} {...at.props} aria-label={t('Alarm time')} aria-invalid={invalid || undefined}
          className={`${FIELD} ${NUM_WIDTH}`} style={invalid ? { borderColor: 'var(--status-red)' } : undefined} data-alarm-at onChange={(e) => at.set(e.target.value)} />
        <Segmented label={t('Alarm')} shape="pill" height={20} value={m.alarm.on ? 'on' : 'off'}
          onChange={(v) => turn(v === 'on')} options={[['off', t('off')], ['on', t('on')]] as const} />
      </div>
      <NoteField {...label.props} maxLength={LABEL_MAX} placeholder={t('Label, if you like: «call»')} aria-label={t('Label')} data-alarm-label
        onChange={(e) => label.set(e.target.value)} />
      {left !== null
        ? <span className="text-11 aq-ink2" data-alarm-left>{t('Calls at {t}, in {left}.', { t: m.alarm.at, left: clockOf(Math.ceil(Math.max(0, left) / MIN)) })}</span>
        : <span className="text-10 aq-ink3">{at.value ? t('Off.') : t('Set a time, then switch it on.')}</span>}
      <SaveFailed />
    </div>
  )
}

function PomoPart({ pomo }: { pomo: PomoPhase }) {
  const h = useHealth()
  return (
    <div className="flex flex-col gap-6" data-timer-modes-part="pomo">
      <span className="text-11 aq-ink2">
        {pomo.phase === 'off' ? t('{w} min of work, {r} min of rest.', { w: h.s.pomo.work, r: h.s.pomo.rest })
          : pomo.phase === 'work' ? t('Work: {m} min left of {w}.', { m: Math.max(0, Math.ceil(pomo.left / MIN)), w: h.s.pomo.work })
            : t('Rest: {t} left. The rest is the ordinary break.', { t: leftOf(pomo.left) })}
      </span>
      <span className="flex items-center gap-6">
        {pomo.phase === 'off'
          ? <button type="button" className={SOLID} data-pomo-start disabled={!h.s.on} onClick={startPomo}>{t('Start')}</button>
          : <button type="button" className={BTN} data-pomo-stop onClick={() => setHealthSettings({ pomo: { ...h.s.pomo, on: false } })}>{t('Stop')}</button>}
        <button type="button" className="aq-btn icon ml-auto" aria-label={t('Pomodoro settings')} title={t('Pomodoro settings')} data-pomo-settings onClick={openHealthSettings}><Settings2 size={12} /></button>
      </span>
      {!h.s.on && <span className="text-10 aq-ink3">{t('Health and time is off in the settings.')}</span>}
    </div>
  )
}

/* ------------------------------------------------------------ the calls */

const callTitle = (c: Call): string => ({
  timer: t('Timer'), alarm: t('Alarm'), 'pomo-work': t('Pomodoro: time for a break'), 'pomo-rest': t('Pomodoro: the break is over'),
})[c.kind]

const callHint = (c: Call): string | null => (c.kind === 'pomo-work' ? t('«OK» starts the break.') : c.kind === 'pomo-rest' ? t('«OK» ends the break.') : null)

const OPS = { startBreak, finishBreak }

/**
 * The layer over the terminal: reads the server's state when the window
 * opens and when it comes back (focus, waking), hears the other windows'
 * changes, and shows what calls — in every window, so the one in view
 * shows it; an answer in one clears the others. One window sounds it
 * (holdCaller), the one that last came into view or focus. A call shows,
 * and sounds, after a fresh read of the server confirms it is still due,
 * so one answered in another window does not call again. Like the break's
 * notice, Escape does not dismiss it: «OK» or «+5 мин» does.
 * It wakes at the next moment something is due and keeps no timer while
 * nothing runs; after a sleep the focus and visibility re-check catch up.
 * Absolutely placed inside the terminal column; `top` is the terminal's top.
 */
export function TimerCalls({ top }: { top: number }) {
  const { m, pomoQuiet } = useModes()
  const [now, setNow] = useState(modesNow)
  const sounds = useRef(false)
  const [shown, setShown] = useState<readonly string[]>([])
  const shownRef = useRef(shown)
  const pomo = usePomo(now)
  const calls = callsDue(m, now, pomo, pomoQuiet)

  useEffect(() => listenToOtherWindows(), [])
  useEffect(() => unlockAudioOnGesture(), [])
  useEffect(() => {
    const ctl = new AbortController()
    const place = holdCaller((held) => { sounds.current = held })
    const wake = () => {
      setNow(modesNow())
      if (document.visibilityState === 'hidden') return
      place.claim()
      void loadModes(ctl.signal).catch(() => undefined)
    }
    wake()
    window.addEventListener('focus', wake)
    document.addEventListener('visibilitychange', wake)
    return () => {
      ctl.abort()
      place.release()
      window.removeEventListener('focus', wake)
      document.removeEventListener('visibilitychange', wake)
    }
  }, [])

  const next = untilNextCall(m, now, pomo, pomoQuiet)
  useEffect(() => {
    if (next === null) return
    const id = window.setTimeout(() => setNow(modesNow()), Math.min(next, MAX_TIMEOUT_MS))
    return () => window.clearTimeout(id)
  }, [next, now])

  // A new call is read again from the server before it shows and sounds; one gone is dropped at once.
  const keys = calls.map((c) => c.key).join(' ')
  useEffect(() => {
    const due = keys ? keys.split(' ') : []
    const fresh = due.filter((k) => !shownRef.current.includes(k))
    const show = (list: readonly string[]) => { shownRef.current = list; setShown(list) }
    if (!fresh.length) {
      if (due.length !== shownRef.current.length) show(due)
      return
    }
    let live = true
    void loadModes().catch(() => undefined).then(() => {
      if (!live) return
      const at = modesNow()
      const h = getHealth()
      const s = getModes()
      const still = callsDue(s.m, at, pomoPhase(h.d, h.s, at), s.pomoQuiet).map((c) => c.key)
      setNow(at)
      show(still)
      if (still.some((k) => fresh.includes(k)) && sounds.current && readPreferences().timerSound) beep()
    })
    return () => { live = false }
  }, [keys])

  const visible = calls.filter((c) => shown.includes(c.key))
  if (!visible.length) return null
  return (
    // Over the title row's cards (z-[60], the same layer, later in the page)
    <div className="absolute right-16 z-[60] flex flex-col gap-6" style={{ top }} data-timer-calls>
      {visible.map((c) => {
        const hint = callHint(c)
        return (
          <Notice key={c.key} role="alert" label={callTitle(c)} data-timer-call={c.kind}
            icon={c.kind === 'alarm' ? <AlarmClock size={12} /> : <Timer size={12} />} title={callTitle(c)} aside={timeOfDay(c.due)}>
            {c.label && <span className="text-12" data-timer-call-label>{c.label}</span>}
            {hint && <span className="text-11 aq-ink2">{hint}</span>}
            <SaveFailed />
            <span className="flex items-center gap-6">
              <button type="button" data-nodrag data-timer-call-ok className={SOLID} onMouseDown={keepFocus} onClick={() => answerCall(c, 'ok', OPS)}>{t('OK')}</button>
              <button type="button" data-nodrag data-timer-call-snooze className={BTN} onMouseDown={keepFocus} onClick={() => answerCall(c, 'snooze', OPS)}>{t('+{n} min', { n: SNOOZE_MIN })}</button>
            </span>
          </Notice>
        )
      })}
    </div>
  )
}
