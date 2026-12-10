import { describe, expect, it, vi } from 'vitest'

import { leftOf } from '../health/healthModel'
import {
  MODES_DEFAULT, alarmLeft, answer, callsDue, cleanModes, nextAlarm, pomoPhase, runningModes, setAlarm,
  startTimer, stopTimer, tickOf, timerLeft, typedTime, untilNextCall, type Modes, type PomoPhase,
} from './modesModel'

const MIN = 60_000
const T0 = new Date(2026, 11, 6, 10, 0, 0).getTime()
const OFF: PomoPhase = { phase: 'off' }
const ops = () => ({ startBreak: vi.fn(), finishBreak: vi.fn() })
/** What the server sends back and a reopened window reads: the same state through JSON. */
const restart = (m: Modes) => cleanModes(JSON.parse(JSON.stringify(m)))
const POMO = { on: true, pomo: { on: true, work: 25, rest: 5 } }

describe('the alarm time as typed', () => {
  it('reads HH:MM, 24 h, with or without the colon; says what is not a time', () => {
    expect(['930', '9:30', '09:30', '2359', ' 7:05 ', ''].map(typedTime)).toEqual(['09:30', '09:30', '09:30', '23:59', '07:05', ''])
    expect(['24:00', '9:60', '11:30 PM', 'abc', '1'].map(typedTime)).toEqual([null, null, null, null, null])
  })
})

describe('the timer', () => {
  it('starts, counts down from its end moment, stops', () => {
    const m = startTimer(MODES_DEFAULT, T0, 20, ' чайник ')
    expect(m.timer).toEqual({ end: T0 + 20 * MIN, min: 20, label: 'чайник' })
    expect(timerLeft(m, T0 + 5 * MIN)).toBe(15 * MIN)
    expect(leftOf(timerLeft(m, T0 + 5 * MIN)!)).toBe('15:00')
    expect(callsDue(m, T0 + 19 * MIN, OFF)).toEqual([])
    expect(timerLeft(stopTimer(m), T0)).toBeNull()
  })

  it('calls when it ends, with its label', () => {
    const m = startTimer(MODES_DEFAULT, T0, 20, 'чайник')
    expect(callsDue(m, T0 + 20 * MIN, OFF)).toEqual([{ kind: 'timer', key: `timer:${T0 + 20 * MIN}`, label: 'чайник', due: T0 + 20 * MIN }])
  })

  it('an expiry during a sleep or a restart is found at once on the first look after', () => {
    const m = restart(startTimer(MODES_DEFAULT, T0, 5))
    // the laptop slept from minute 1 to minute 90: no tick in between, the first look calls
    const calls = callsDue(m, T0 + 90 * MIN, OFF)
    expect(calls.map((c) => c.kind)).toEqual(['timer'])
    expect(calls[0]!.due).toBe(T0 + 5 * MIN)
  })

  it('OK stops it; +5 calls again in five minutes from now', () => {
    const m = startTimer(MODES_DEFAULT, T0, 5)
    const call = callsDue(m, T0 + 7 * MIN, OFF)[0]!
    expect(answer(m, call, 'ok', T0 + 7 * MIN, ops()).m.timer.end).toBeNull()
    const snoozed = answer(m, call, 'snooze', T0 + 7 * MIN, ops()).m
    expect(snoozed.timer.end).toBe(T0 + 12 * MIN)
    expect(callsDue(snoozed, T0 + 11 * MIN, OFF)).toEqual([])
    expect(callsDue(snoozed, T0 + 12 * MIN, OFF).map((c) => c.kind)).toEqual(['timer'])
  })
})

describe('the alarm', () => {
  it('a time still ahead today calls today; one already past calls tomorrow', () => {
    expect(nextAlarm('10:30', T0)).toBe(new Date(2026, 11, 6, 10, 30).getTime())
    expect(nextAlarm('09:15', T0)).toBe(new Date(2026, 11, 7, 9, 15).getTime())
    expect(nextAlarm('10:00', T0)).toBe(new Date(2026, 11, 7, 10, 0).getTime())
  })

  it('switched on it calls at its time; off it keeps the time and forgets the moment', () => {
    const on = setAlarm(MODES_DEFAULT, T0, '10:30', true, 'созвон')
    expect(on.alarm).toEqual({ at: '10:30', on: true, next: new Date(2026, 11, 6, 10, 30).getTime(), label: 'созвон' })
    expect(alarmLeft(on, T0)).toBe(30 * MIN)
    expect(callsDue(on, T0 + 29 * MIN, OFF)).toEqual([])
    expect(callsDue(restart(on), T0 + 30 * MIN, OFF).map((c) => [c.kind, c.label])).toEqual([['alarm', 'созвон']])
    const off = setAlarm(on, T0, '10:30', false)
    expect(off.alarm).toEqual({ at: '10:30', on: false, next: null, label: 'созвон' })
    expect(alarmLeft(off, T0)).toBeNull()
  })

  it('a wrong time does not switch it on', () => {
    expect(setAlarm(MODES_DEFAULT, T0, '25:00', true).alarm.on).toBe(false)
  })

  it('OK switches it off; +5 calls again in five minutes', () => {
    const on = setAlarm(MODES_DEFAULT, T0, '10:30', true)
    const at = T0 + 31 * MIN
    const call = callsDue(on, at, OFF)[0]!
    expect(answer(on, call, 'ok', at, ops()).m.alarm).toMatchObject({ on: false, next: null, at: '10:30' })
    const snoozed = answer(on, call, 'snooze', at, ops()).m
    expect(snoozed.alarm).toMatchObject({ on: true, next: at + 5 * MIN })
  })
})

describe('several at once', () => {
  it('the chosen mode is drawn, the others run in the background, and both call', () => {
    let m = startTimer(MODES_DEFAULT, T0, 20)
    m = setAlarm(m, T0, '10:10', true)
    expect(runningModes(m, OFF)).toEqual(['timer', 'alarm'])
    expect(runningModes(m, OFF).filter((x) => x !== 'timer')).toEqual(['alarm'])
    expect(callsDue(m, T0 + 25 * MIN, OFF).map((c) => c.kind)).toEqual(['timer', 'alarm'])
    // answering one leaves the other calling
    const call = callsDue(m, T0 + 25 * MIN, OFF)[1]!
    const after = answer(m, call, 'ok', T0 + 25 * MIN, ops()).m
    expect(callsDue(after, T0 + 25 * MIN, OFF).map((c) => c.kind)).toEqual(['timer'])
  })

  it('a timer and an alarm never touch the break or the work time', () => {
    const o = ops()
    let m = startTimer(MODES_DEFAULT, T0, 1)
    m = setAlarm(m, T0, '10:01', true)
    for (const c of callsDue(m, T0 + 2 * MIN, OFF)) { answer(m, c, 'ok', T0 + 2 * MIN, o); answer(m, c, 'snooze', T0 + 2 * MIN, o) }
    expect(o.startBreak).not.toHaveBeenCalled()
    expect(o.finishBreak).not.toHaveBeenCalled()
  })
})

describe('the pomodoro', () => {
  it('reads its phase from the health counter: off, work, rest', () => {
    expect(pomoPhase({ pomo: 10, away: null }, { on: true, pomo: { on: false, work: 25, rest: 5 } }, T0)).toEqual({ phase: 'off' })
    expect(pomoPhase({ pomo: 10, away: null }, { ...POMO, on: false }, T0)).toEqual({ phase: 'off' })
    expect(pomoPhase({ pomo: 10, away: null }, POMO, T0)).toEqual({ phase: 'work', left: 15 * MIN })
    expect(pomoPhase({ pomo: 0, away: T0 }, POMO, T0 + 2 * MIN)).toEqual({ phase: 'rest', left: 3 * MIN })
    expect(runningModes(MODES_DEFAULT, { phase: 'work', left: 1 })).toEqual(['pomo'])
  })

  it('the end of work calls; OK starts the ordinary break', () => {
    const o = ops()
    const phase = pomoPhase({ pomo: 25, away: null }, POMO, T0)
    const call = callsDue(MODES_DEFAULT, T0, phase)[0]!
    expect(call.kind).toBe('pomo-work')
    const got = answer(MODES_DEFAULT, call, 'ok', T0, o)
    expect(o.startBreak).toHaveBeenCalledOnce()
    expect(o.finishBreak).not.toHaveBeenCalled()
    expect(got.m).toBe(MODES_DEFAULT)
  })

  it('the end of the rest calls; OK ends the break, and work starts again', () => {
    const o = ops()
    const phase = pomoPhase({ pomo: 0, away: T0 }, POMO, T0 + 6 * MIN)
    const call = callsDue(MODES_DEFAULT, T0 + 6 * MIN, phase)[0]!
    expect(call.kind).toBe('pomo-rest')
    answer(MODES_DEFAULT, call, 'ok', T0 + 6 * MIN, o)
    expect(o.finishBreak).toHaveBeenCalledOnce()
    expect(o.startBreak).not.toHaveBeenCalled()
  })

  it('+5 keeps it quiet five minutes, then it calls again', () => {
    const o = ops()
    const phase = pomoPhase({ pomo: 26, away: null }, POMO, T0)
    const call = callsDue(MODES_DEFAULT, T0, phase)[0]!
    const { pomoQuiet } = answer(MODES_DEFAULT, call, 'snooze', T0, o)
    expect(pomoQuiet).toBe(T0 + 5 * MIN)
    expect(o.startBreak).not.toHaveBeenCalled()
    expect(callsDue(MODES_DEFAULT, T0 + 4 * MIN, phase, pomoQuiet)).toEqual([])
    expect(callsDue(MODES_DEFAULT, T0 + 5 * MIN, phase, pomoQuiet).map((c) => c.kind)).toEqual(['pomo-work'])
  })
})

describe('the stored state', () => {
  it('anything wrong takes its default', () => {
    expect(cleanModes(null)).toEqual(MODES_DEFAULT)
    expect(cleanModes({ timer: { end: 'x', min: 0 }, alarm: { at: '7:3', on: true, next: 5 } })).toEqual(MODES_DEFAULT)
    expect(cleanModes({ alarm: { at: '07:30', on: false, next: 5 } }).alarm).toEqual({ at: '07:30', on: false, next: null, label: '' })
  })
})

describe('what wakes the clock', () => {
  it('nothing running: no tick in the title row and no wake-up for calls', () => {
    for (const mode of ['auto', 'timer', 'alarm', 'pomo'] as const) expect(tickOf(mode, MODES_DEFAULT, OFF)).toBeNull()
    expect(untilNextCall(MODES_DEFAULT, T0, OFF)).toBeNull()
  })

  it('the title row ticks each second for seconds shown, each minute for an alarm, never for what runs unshown', () => {
    const m = setAlarm(startTimer(MODES_DEFAULT, T0, 20), T0, '11:00', true)
    expect(tickOf('timer', m, OFF)).toBe(1000)
    expect(tickOf('alarm', m, OFF)).toBe(MIN)
    expect(tickOf('auto', m, OFF)).toBeNull()
    expect(tickOf('pomo', m, OFF)).toBeNull()
    expect(tickOf('pomo', MODES_DEFAULT, { phase: 'rest', left: MIN })).toBe(1000)
    expect(tickOf('pomo', MODES_DEFAULT, { phase: 'work', left: MIN })).toBeNull()
  })

  it('calls wake at the nearest end: timer, alarm, the rest, a snooze; the work end comes with the health counter', () => {
    const m = setAlarm(startTimer(MODES_DEFAULT, T0, 20), T0, '10:05', true)
    expect(untilNextCall(m, T0, OFF)).toBe(5 * MIN)
    expect(untilNextCall(m, T0, { phase: 'rest', left: 2 * MIN })).toBe(2 * MIN)
    expect(untilNextCall(m, T0, OFF, T0 + MIN)).toBe(MIN)
    expect(untilNextCall(MODES_DEFAULT, T0, { phase: 'work', left: 1 })).toBeNull()
    // past ends are calls already, not wake-ups
    expect(untilNextCall(m, T0 + 6 * MIN, OFF)).toBe(14 * MIN)
  })
})
