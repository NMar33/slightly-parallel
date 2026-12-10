import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const server = vi.hoisted(() => ({ modes: null as unknown, posts: [] as unknown[], down: false }))
vi.mock('../../../../lib/getJson', () => ({
  postJson: vi.fn((path: string, body: Record<string, unknown>) => {
    if (path !== '/api/time/reminders') return Promise.resolve({})
    if (server.down) return Promise.reject(new Error('offline'))
    server.posts.push(body)
    const cur = (server.modes ?? {}) as Record<string, Record<string, unknown>>
    // the server's rule: a change applies only while the moment it saw is still so
    const seen = (body.seen ?? {}) as Record<string, unknown>
    const field = { timer: 'end', alarm: 'next' } as const
    if (Object.entries(seen).some(([k, v]) => (cur[k]?.[field[k as 'timer' | 'alarm']] ?? null) !== v)) return Promise.resolve({ ...cur, applied: false })
    const next: Record<string, unknown> = { ...cur }
    for (const k of ['timer', 'alarm']) if (body[k]) next[k] = { ...cur[k], ...(body[k] as object) }
    server.modes = next
    return Promise.resolve({ ...next, applied: true })
  }),
  getJson: vi.fn((path: string) => Promise.resolve(path === '/api/time/sport' ? {
    day: '2031-04-14', exercises: [
      { id: 'push-ups', name: 'Push-ups', input_kind: 'reps', weight_kind: 'bodyweight' },
      { id: 'plank', name: 'Plank', input_kind: 'duration', weight_kind: 'none' },
      { id: 'run', name: 'Treadmill run', input_kind: 'distance_time', weight_kind: 'none' },
    ],
    entries: [{ exercise: 'push-ups', sets: [10, 10, 10] }, { exercise: 'run', sets: [1.5] },
      { exercise: 'plank', sets: [45, 15] }, { exercise: 'push-ups', sets: [10] }],
    stats: { 'push-ups': { today: 40 }, plank: { today: 60 }, run: { today: 1.5 } }, units_by_day: { '2031-04-14': 165 },
    latest: {}, settings: { body_weight: null },
  } : path === '/api/time/reminders' ? server.modes ?? {} : path.startsWith('/api/time/summary') ? { today_min: 0 } : {})),
}))
vi.mock('../../../../lib/uiPrefs', () => ({ persistPref: vi.fn((k: string, v: string) => localStorage.setItem(k, v)) }))

import { getHealth, resetHealthStore, setHealthSettings, tick } from '../health/healthModel'
import { readPreferences, useWindowPreferences } from '../WindowSettings'
import { TimerCalls, TimerSlot } from './TimerModes'
import { getModes, resetModesStore } from './modesModel'

const T0 = new Date(2026, 11, 6, 10, 0, 0).getTime()
const MIN = 60_000
const PREFS = 'sp-aqua-window-layout'
let now = T0
/** Two tones a beep. */
let tones = 0
let contexts = 0
let resumes = 0
const beeps = () => tones / 2

/** A browser's audio context: suspended until resumed after a gesture. */
class FakeAudio {
  currentTime = 0
  destination = {}
  state = 'suspended'
  constructor() { contexts += 1 }
  resume() { resumes += 1; this.state = 'running'; return Promise.resolve() }
  createOscillator() { tones += 1; return { frequency: { value: 0 }, connect: (g: unknown) => g, start() {}, stop() {} } }
  createGain() { return { gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect: (d: unknown) => d } }
}

/** navigator.locks as a browser keeps one: one holder, the rest wait in turn; `steal` takes it from the holder. */
function fakeLocks() {
  type Item = { cb: () => unknown; resolve: () => void; reject: (e: unknown) => void }
  let holder: { stolen: (e: unknown) => void } | null = null
  const queue: Item[] = []
  const grant = () => {
    if (holder || !queue.length) return
    const q = queue.shift()!
    let done = false
    const finish = () => { if (done) return; done = true; holder = null; q.resolve(); grant() }
    holder = { stolen: (e) => { if (done) return; done = true; holder = null; q.reject(e) } }
    void Promise.resolve(q.cb()).then(finish, finish)
  }
  return {
    request: (_: string, opts: { steal?: boolean }, cb: () => unknown) => new Promise<void>((resolve, reject) => {
      const item = { cb, resolve, reject }
      if (opts?.steal && holder) { holder.stolen(new DOMException('stolen', 'AbortError')); queue.unshift(item) } else queue.push(item)
      grant()
    }),
  }
}

function wrap(children: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{children}</QueryClientProvider>)
}

const flush = () => act(async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve() })
/** The clock moves to `ms`, and the window's timers with it; a call shows after its read of the server. */
const at = async (ms: number) => { act(() => { const d = ms - now; now = ms; vi.advanceTimersByTime(d) }); await flush() }
const setPrefs = (p: object) => localStorage.setItem(PREFS, JSON.stringify(p))

/** The window settings' own instance, as TermApp holds it. */
function SoundOff() {
  const { update } = useWindowPreferences()
  return <button type="button" data-testid="sound-off" onClick={() => update({ timerSound: false })} />
}

describe('the title row timer modes', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
    localStorage.clear()
    now = T0
    tones = 0
    contexts = 0
    resumes = 0
    server.modes = null
    server.posts = []
    server.down = false
    resetHealthStore(() => now)
    resetModesStore(() => now)
    vi.stubGlobal('AudioContext', FakeAudio)
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

  it('auto shows the work counter in the square; the card offers the five modes as a radiogroup, and the choice is a window preference', async () => {
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    const square = container.querySelector<HTMLElement>('[data-timer-modes-switch]')!
    expect(square.querySelector('[data-square-top]')!.textContent).toBe('0:00')
    // A sign in every mode; under the value, in words, what the counter reaches next (a reminder when it comes sooner), no coloured dot.
    expect(square.querySelector('[data-square-small]')!.textContent).toBe('water in 45 min')
    expect(square.querySelector('[data-square-small] [style*="background"]')).toBeNull()
    expect(square.querySelector('[data-timer-modes-value] svg')).not.toBeNull()
    expect(square.getAttribute('aria-label')).toMatch(/^Auto, 0:00 without a break, /)
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    const group = screen.getByRole('radiogroup', { name: 'Shown in the title row' })
    expect([...group.querySelectorAll('[role="radio"]')].map((r) => r.textContent)).toEqual(['Auto', 'Timer', 'Alarm', 'Pomodoro', 'Sport'])
    // The day's health, which a click on the health label used to open, is the card's Auto part.
    expect(container.querySelector('[data-health-day]')).not.toBeNull()
    fireEvent.click(screen.getByRole('radio', { name: 'Timer' }))
    expect(readPreferences().sessionTimerMode).toBe('timer')
    expect(container.querySelector('[data-timer-modes="timer"]')).not.toBeNull()
    expect(server.posts).toEqual([])
  })

  it('the card is the title row\'s shared card: no close button, Escape gives the focus back to the modes button', async () => {
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    const button = container.querySelector<HTMLElement>('[data-timer-modes-switch]')!
    fireEvent.click(button)
    const card = container.querySelector('[data-title-card]')!
    expect(card.getAttribute('aria-label')).toBe('Title-row timer')
    expect(card.querySelector('[aria-label="Close"]')).toBeNull()
    screen.getByRole('radio', { name: 'Timer' }).focus()
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    expect(container.querySelector('[data-title-card]')).toBeNull()
    expect(document.activeElement).toBe(button)
  })

  it('shows one total per recorded group, newest first, and names the exercises in the tooltip and accessible name', async () => {
    const { container } = wrap(<TimerSlot folded={false} />)
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.click(screen.getByRole('radio', { name: 'Sport' }))
    await flush()
    expect(readPreferences().sessionTimerMode).toBe('sport')
    expect(container.querySelector('[data-square-top]')?.textContent).toBe('165')
    expect(container.querySelector('[data-square-small]')?.textContent).toBe('30 · 1.5 · 1:00 · 10')
    const square = container.querySelector('[data-timer-modes-switch]')!
    expect(square.getAttribute('aria-label')).toContain('Push-ups 30, Treadmill run 1.5 km, Plank 1:00, Push-ups 10')
    expect(square.getAttribute('title')).toBe(square.getAttribute('aria-label'))
    const cardSummary = screen.getByTitle('Push-ups 30, Treadmill run 1.5 km, Plank 1:00, Push-ups 10')
    expect(cardSummary.querySelector('[aria-hidden]')).toHaveTextContent('30 · 1.5 · 1:00 · 10')
    expect(screen.getByRole('button', { name: 'Record' })).toBeTruthy()
  })

  it('a timer started with a label counts down in the title row, calls with a notice and a sound; +5 and OK', async () => {
    setPrefs({ sessionTimerMode: 'timer' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.click(screen.getByRole('radio', { name: '5 min' }))
    fireEvent.change(container.querySelector('[data-timer-label]')!, { target: { value: 'чайник' } })
    fireEvent.click(container.querySelector('[data-timer-start]')!)
    await flush()
    expect(getModes().m.timer).toEqual({ end: T0 + 5 * MIN, min: 5, label: 'чайник' })
    expect(server.posts.at(-1)).toEqual({ timer: { end: T0 + 5 * MIN, min: 5, label: 'чайник' }, seen: { timer: null } })
    await at(T0 + 61_000)
    expect(container.querySelector('[data-timer-modes-value]')!.textContent).toBe('3:59')
    expect(container.querySelector('[data-timer-call]')).toBeNull()
    expect(beeps()).toBe(0)
    await at(T0 + 5 * MIN)
    expect(container.querySelector('[data-timer-call="timer"]')).not.toBeNull()
    expect(container.querySelector('[data-timer-call-label]')!.textContent).toBe('чайник')
    expect(beeps()).toBe(1)
    fireEvent.click(container.querySelector('[data-timer-call-snooze]')!)
    expect(getModes().m.timer.end).toBe(T0 + 10 * MIN)
    expect(container.querySelector('[data-timer-call]')).toBeNull()
    await at(T0 + 10 * MIN)
    expect(beeps()).toBe(2)
    fireEvent.click(container.querySelector('[data-timer-call-ok]')!)
    expect(getModes().m.timer.end).toBeNull()
    expect(container.querySelector('[data-timer-call]')).toBeNull()
    await flush()
  })

  it('every mode says in words what comes next: a running timer its end, an idle pomodoro that it is off', async () => {
    setPrefs({ sessionTimerMode: 'timer' })
    server.modes = { timer: { end: T0 + 20 * MIN, min: 20, label: '' } }
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    const square = () => container.querySelector<HTMLElement>('[data-timer-modes-switch]')!
    const at = new Date(T0 + 20 * MIN)
    const end = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`
    expect(square().querySelector('[data-square-top]')!.textContent).toBe('20:00')
    expect(square().querySelector('[data-square-small]')!.textContent).toBe(`until ${end}`)
    expect(square().getAttribute('aria-label')).toBe(`Timer, 20:00 left, until ${end}`)
    act(() => { localStorage.setItem(PREFS, JSON.stringify({ sessionTimerMode: 'pomo' })); window.dispatchEvent(new StorageEvent('storage', { key: PREFS })) })
    expect(square().querySelector('[data-square-top]')!.textContent).toBe('25:00')
    expect(square().querySelector('[data-square-small]')!.textContent).toBe('off')
    expect(square().getAttribute('aria-label')).toBe('Pomodoro, 25 min work, 5 min rest, off; also running: Timer')
  })

  it('a timer that ran out while the window was closed calls at once when it opens', async () => {
    setPrefs({ sessionTimerMode: 'timer' })
    server.modes = { timer: { end: T0 - 30 * MIN, min: 20, label: 'чай' } }
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    expect(container.querySelector('[data-timer-call="timer"]')).not.toBeNull()
    expect(container.querySelector('[data-timer-modes-value="due"]')!.textContent).toBe('0:00')
    expect(container.querySelector('[data-timer-modes-switch] [data-square-small]')!.textContent).toBe('чай')
  })

  it('after a sleep the first wake-up calls at once', async () => {
    server.modes = { timer: { end: T0 + 5 * MIN, min: 5, label: '' } }
    const { container } = wrap(<TimerCalls top={0} />)
    await flush()
    // the laptop slept: the clock jumped, no timer ran in between; the window comes back
    now = T0 + 90 * MIN
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    await flush()
    expect(container.querySelector('[data-timer-call="timer"]')).not.toBeNull()
    await flush()
  })

  it('with nothing running no timer is kept', async () => {
    // a mode of its own shown (Auto draws the health label, whose day queries keep the query client's timers)
    setPrefs({ sessionTimerMode: 'timer' })
    wrap(<span />)
    await flush()
    const base = vi.getTimerCount()
    wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    expect(vi.getTimerCount()).toBe(base)
  })

  it('the sound switched off in the window settings: the call still shows, silently', async () => {
    server.modes = { timer: { end: T0 + MIN, min: 1, label: '' } }
    const { container } = wrap(<><SoundOff /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(screen.getByTestId('sound-off'))
    await at(T0 + MIN)
    expect(container.querySelector('[data-timer-call="timer"]')).not.toBeNull()
    expect(beeps()).toBe(0)
  })

  it('an alarm shows its time and what is left; another mode running lights the square and is said in its name and the card', async () => {
    setPrefs({ sessionTimerMode: 'alarm' })
    server.modes = { timer: { end: T0 + 20 * MIN, min: 20, label: '' } }
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.change(container.querySelector('[data-alarm-at]')!, { target: { value: '11:30' } })
    fireEvent.click(screen.getByRole('radio', { name: 'on' }))
    expect(getModes().m.alarm).toMatchObject({ at: '11:30', on: true, next: T0 + 90 * MIN })
    expect(container.querySelector('[data-timer-modes-value]')!.textContent).toBe('11:30')
    expect(container.querySelector('[data-timer-modes-switch] [data-square-small]')!.textContent).toBe('in 1 h 30 min')
    // The square takes the pale pressed look; no second dot. The card and the name say what else runs.
    expect(container.querySelector('[data-timer-modes-switch]')!.getAttribute('data-on')).toBe('true')
    expect(container.querySelector('span[data-timer-modes-also]')).toBeNull()
    expect(container.querySelector('[data-timer-modes-switch]')!.getAttribute('aria-label')).toBe('Alarm, 11:30, in 1 h 30 min; also running: Timer')
    expect(container.querySelector('[data-timer-modes-running]')!.textContent).toBe('also running: Timer')
    expect(screen.getByRole('radio', { name: 'Timer' }).textContent).toBe('Timer')
    await flush()
  })

  it('the pomodoro starts from the card; the end of work calls and OK starts the ordinary break, the rest\'s end ends it', async () => {
    setPrefs({ sessionTimerMode: 'pomo' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.click(container.querySelector('[data-pomo-start]')!)
    expect(getHealth().s.pomo.on).toBe(true)
    act(() => { for (let m = 0; m <= 25; m += 1) { now = T0 + m * MIN; tick(now) } })
    await flush()
    expect(container.querySelector('[data-timer-call="pomo-work"]')).not.toBeNull()
    fireEvent.click(container.querySelector('[data-timer-call-ok]')!)
    expect(getHealth().d.away).toBe(T0 + 25 * MIN)
    await flush()
    await at(T0 + 30 * MIN)
    expect(container.querySelector('[data-timer-call="pomo-rest"]')).not.toBeNull()
    fireEvent.click(container.querySelector('[data-timer-call-ok]')!)
    expect(getHealth().d.away).toBeNull()
    act(() => setHealthSettings({ pomo: { on: false, work: 25, rest: 5 } }))
    await flush()
  })

  it('the pomodoro\'s work shows whole minutes (it moves with the health counter); a long label ends in «…»', async () => {
    setPrefs({ sessionTimerMode: 'pomo' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.click(container.querySelector('[data-pomo-start]')!)
    // 7 min 40 s of work: 17 min 20 s left, shown as 18:00 — never a second that will not move.
    act(() => { for (let ms = 0; ms <= 460_000; ms += 20_000) { now = T0 + ms; tick(now) } })
    await flush()
    const top = () => container.querySelector('[data-timer-modes-switch] [data-square-top]')!.textContent
    expect(top()).toMatch(/:00$/)
    expect(top()).toBe('18:00')
    act(() => setHealthSettings({ pomo: { on: false, work: 25, rest: 5 } }))
    // The timer's label is words in a truncating span, so a long one is cut with «…».
    act(() => { localStorage.setItem(PREFS, JSON.stringify({ sessionTimerMode: 'timer' })); window.dispatchEvent(new StorageEvent('storage', { key: PREFS })) })
    const field = container.querySelector<HTMLInputElement>('[data-timer-label]')!
    fireEvent.change(field, { target: { value: 'a very long label that does not fit the square' } })
    fireEvent.blur(field)
    await flush()
    expect(container.querySelector('[data-timer-modes-switch] [data-square-small] > .truncate')!.textContent).toBe('a very long label that does not fit the square')
  })

  it('a call answered in another window does not show here: the server is read again first', async () => {
    server.modes = { timer: { end: T0 + MIN, min: 1, label: '' } }
    const { container } = wrap(<TimerCalls top={0} />)
    await flush()
    server.modes = { timer: { end: null, min: 1, label: '' } }   // OK in the other window; this one did not hear
    await at(T0 + MIN)
    expect(container.querySelector('[data-timer-call]')).toBeNull()
    expect(beeps()).toBe(0)
    expect(getModes().m.timer.end).toBeNull()
  })

  it('+5 in a window that missed another\'s OK does not start the stopped timer again', async () => {
    server.modes = { timer: { end: T0 + MIN, min: 1, label: '' } }
    const { container } = wrap(<TimerCalls top={0} />)
    await flush()
    await at(T0 + MIN)
    expect(container.querySelector('[data-timer-call="timer"]')).not.toBeNull()
    server.modes = { timer: { end: null, min: 1, label: '' } }   // OK elsewhere meanwhile
    fireEvent.click(container.querySelector('[data-timer-call-snooze]')!)
    await flush()
    expect(server.posts.at(-1)).toEqual({ timer: { end: T0 + 6 * MIN, min: 1, label: '' }, seen: { timer: T0 + MIN } })
    expect((server.modes as { timer: { end: unknown } }).timer.end).toBeNull()
    expect(getModes().m.timer.end).toBeNull()
    expect(container.querySelector('[data-timer-call]')).toBeNull()
  })

  it('with two windows open both show the call, one sounds it: the one that came into view last', async () => {
    vi.stubGlobal('navigator', { ...navigator, locks: fakeLocks() })
    server.modes = { timer: { end: T0 + MIN, min: 1, label: '' } }
    const hidden = wrap(<TimerCalls top={0} />)
    await flush()
    const inView = wrap(<TimerCalls top={0} />)   // comes into view: takes the sound from the first
    await flush()
    await at(T0 + MIN)
    expect(hidden.container.querySelectorAll('[data-timer-call]')).toHaveLength(1)
    expect(inView.container.querySelectorAll('[data-timer-call]')).toHaveLength(1)
    expect(beeps()).toBe(1)
    // OK in one clears the other: both hear the answer
    fireEvent.click(inView.container.querySelector('[data-timer-call-ok]')!)
    await flush()
    expect(hidden.container.querySelectorAll('[data-timer-call]')).toHaveLength(0)
  })

  it('the calls sit over the title row\'s cards, on their layer', async () => {
    server.modes = { timer: { end: T0 - MIN, min: 1, label: '' } }
    const { container } = wrap(<TimerCalls top={0} />)
    await flush()
    expect(container.querySelector('[data-timer-calls]')!.className).toContain('z-[60]')
  })

  it('Escape leaves the call as the break\'s notice: only OK or +5 answer it', async () => {
    server.modes = { timer: { end: T0 - MIN, min: 1, label: '' } }
    const { container } = wrap(<TimerCalls top={0} />)
    await flush()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(container.querySelector('[data-timer-call]')).not.toBeNull()
  })

  it('a change the server did not get is taken back at once, and the card says so', async () => {
    setPrefs({ sessionTimerMode: 'timer' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    server.down = true
    fireEvent.click(container.querySelector('[data-timer-start]')!)
    await flush()
    expect(getModes().m.timer.end).toBeNull()
    expect(screen.getByRole('alert').textContent).toBe('Could not save: the timer and alarm are as they were.')
    server.down = false
    fireEvent.click(container.querySelector('[data-timer-start]')!)
    await flush()
    expect(getModes().m.timer.end).toBe(T0 + 20 * MIN)
    expect(container.querySelector('[data-timer-save-failed]')).toBeNull()
  })

  it('the alarm time is a typed HH:MM field: «930» is saved as 09:30; what is not a time is marked, and left it goes back to the saved time', async () => {
    setPrefs({ sessionTimerMode: 'alarm' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    const field = () => container.querySelector<HTMLInputElement>('[data-alarm-at]')!
    expect(field().type).toBe('text')
    fireEvent.change(field(), { target: { value: '930' } })
    expect(field().hasAttribute('aria-invalid')).toBe(false)
    fireEvent.blur(field())
    await flush()
    expect(getModes().m.alarm.at).toBe('09:30')
    fireEvent.change(field(), { target: { value: '25:00' } })
    expect(field().getAttribute('aria-invalid')).toBe('true')
    fireEvent.keyDown(field(), { key: 'Enter' })
    await flush()
    expect(getModes().m.alarm.at).toBe('09:30')
    expect(field().value).toBe('09:30')
    // Closed with a wrong time: the saved one stays, and the field shows it again.
    fireEvent.change(field(), { target: { value: '99' } })
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    await flush()
    expect(getModes().m.alarm.at).toBe('09:30')
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    expect(field().value).toBe('09:30')
  })

  it('a change another window made first is shown and said; the note goes with the next change', async () => {
    setPrefs({ sessionTimerMode: 'alarm' })
    server.modes = { alarm: { at: '08:00', on: true, next: T0 + 60 * MIN, label: '' } }
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    // another window moves the alarm on the server; this one has not heard yet
    server.modes = { alarm: { at: '07:00', on: true, next: T0 + 30 * MIN, label: '' } }
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.click(screen.getByRole('radio', { name: 'off' }))
    await flush()
    expect(getModes().m.alarm).toMatchObject({ at: '07:00', on: true })
    expect(container.querySelector('[data-timer-save-failed="other"]')!.textContent).toBe('Changed in another window: showing its state.')
    fireEvent.click(screen.getByRole('radio', { name: 'off' }))
    await flush()
    expect(container.querySelector('[data-timer-save-failed]')).toBeNull()
  })

  it('a time and a label typed and then left by Escape or a click outside are saved', async () => {
    setPrefs({ sessionTimerMode: 'alarm' })
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    fireEvent.change(container.querySelector('[data-alarm-at]')!, { target: { value: '11:30' } })
    fireEvent.change(container.querySelector('[data-alarm-label]')!, { target: { value: 'созвон' } })
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    await flush()
    expect(container.querySelector('[data-title-card]')).toBeNull()
    expect(getModes().m.alarm).toMatchObject({ at: '11:30', on: false, label: 'созвон' })
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    expect((container.querySelector('[data-alarm-at]') as HTMLInputElement).value).toBe('11:30')
    // the timer's label the same way, by a click outside
    act(() => { localStorage.setItem(PREFS, JSON.stringify({ sessionTimerMode: 'timer' })); window.dispatchEvent(new StorageEvent('storage', { key: PREFS })) })
    fireEvent.change(container.querySelector('[data-timer-label]')!, { target: { value: 'чай' } })
    fireEvent.mouseDown(document.body)
    await flush()
    expect(container.querySelector('[data-title-card]')).toBeNull()
    expect(getModes().m.timer.label).toBe('чай')
  })

  it('an alarm for tomorrow sets one timeout for its moment, not a wake-up each minute', async () => {
    server.modes = { alarm: { at: '09:00', on: true, next: T0 + 23 * 60 * MIN, label: '' } }
    const spy = vi.spyOn(window, 'setTimeout')
    wrap(<TimerCalls top={0} />)
    await flush()
    expect(spy.mock.calls.map((c) => c[1])).toContain(23 * 60 * MIN)
    expect(spy.mock.calls.map((c) => c[1])).not.toContain(MIN)
    spy.mockRestore()
  })

  it('the alarm\'s time is sent when the field is left, not on each key', async () => {
    setPrefs({ sessionTimerMode: 'alarm' })
    server.modes = { alarm: { at: '11:00', on: true, next: T0 + 60 * MIN, label: '' } }
    const { container } = wrap(<><TimerSlot folded={false} /><TimerCalls top={0} /></>)
    await flush()
    fireEvent.click(container.querySelector('[data-timer-modes-switch]')!)
    const field = container.querySelector('[data-alarm-at]')!
    fireEvent.change(field, { target: { value: '11:3' } })
    fireEvent.change(field, { target: { value: '11:30' } })
    expect(server.posts).toEqual([])
    fireEvent.blur(field)
    await flush()
    expect(server.posts).toEqual([{ alarm: { at: '11:30', on: true, next: T0 + 90 * MIN, label: '' }, seen: { alarm: T0 + 60 * MIN } }])
  })

  it('the call is an alert, read out without taking the focus', async () => {
    server.modes = { timer: { end: T0 - MIN, min: 1, label: 'чай' } }
    wrap(<TimerCalls top={0} />)
    await flush()
    expect(screen.getByRole('alert', { name: 'Timer' })).toBeTruthy()
    expect(document.activeElement).toBe(document.body)
  })
})

describe('the sound\'s place among windows', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('the first window holds it; one coming into view takes it, and the other gets it back when that one closes', async () => {
    vi.stubGlobal('navigator', { ...navigator, locks: fakeLocks() })
    const { holdCaller } = await import('./modesModel')
    const a: boolean[] = []
    const b: boolean[] = []
    const first = holdCaller((held) => a.push(held))
    await flush()
    const second = holdCaller((held) => b.push(held))
    await flush()
    expect([a, b]).toEqual([[true], []])
    second.claim()
    await flush()
    expect([a, b]).toEqual([[true, false], [true]])
    second.release()
    await flush()
    expect(a).toEqual([true, false, true])
    first.release()
  })
})

describe('the call\'s sound', () => {
  beforeEach(() => { contexts = 0; resumes = 0; tones = 0; resetModesStore(); vi.stubGlobal('AudioContext', FakeAudio) })
  afterEach(() => { vi.unstubAllGlobals() })

  it('one audio context for the window, resumed; the first gesture unlocks it before any call', async () => {
    const { beep, unlockAudioOnGesture } = await import('./modesModel')
    const stop = unlockAudioOnGesture()
    fireEvent.pointerDown(window)
    expect(contexts).toBe(1)
    expect(resumes).toBe(1)
    beep()
    beep()
    expect(contexts).toBe(1)
    expect(tones).toBe(4)
    stop()
  })

  it('no audio, or an audio context that cannot be made: nothing is thrown', async () => {
    const { beep } = await import('./modesModel')
    vi.stubGlobal('AudioContext', class { constructor() { throw new Error('no device') } })
    expect(() => beep()).not.toThrow()
    vi.stubGlobal('AudioContext', undefined)
    expect(() => beep()).not.toThrow()
  })
})
