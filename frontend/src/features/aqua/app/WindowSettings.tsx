import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'

import { t } from '../../../i18n/scope/aqua'
import { useFormValidation } from '../../../hooks/useFormValidation'
import { saveSettings, SETTINGS_QUERY_KEY, useSettingsValues } from '../../../lib/settings'
import { SchemePicker } from '../../terminal/SchemePicker'
import { StripSettingsRows } from './tabs/Tab'
import { isZone } from '../../../lib/zoneTime'
import { MAX_ZONES, ZoneEditor } from './Clock'

const SCALES = [1, 1.5, 2] as const
type Scale = typeof SCALES[number]
export type TimerSource = 'operator' | 'agents' | 'off'
/** What the session-timer place shows (tk_79327ab4): the health counter, the countdown, the alarm, the pomodoro. */
export const SESSION_TIMER_MODES = ['auto', 'timer', 'alarm', 'pomo', 'sport'] as const
export type SessionTimerMode = typeof SESSION_TIMER_MODES[number]

export type WindowPreferences = {
  titleScale: Scale
  tabsScale: Scale
  projectTimer: TimerSource
  totalTimer: TimerSource
  showSessionTimer: boolean
  /** The extra time zones the title row's clock card lists (IANA names). */
  clockZones: readonly string[]
  sessionTimerMode: SessionTimerMode
  /** A timer, alarm or pomodoro call plays a short sound. */
  timerSound: boolean
}

const KEY = 'sp-aqua-window-layout'
const defaults: WindowPreferences = { titleScale: 1, tabsScale: 1, projectTimer: 'operator', totalTimer: 'operator', showSessionTimer: true, clockZones: [], sessionTimerMode: 'auto', timerSound: true }
const isScale = (value: unknown): value is Scale => SCALES.some((scale) => scale === value)
const isSource = (value: unknown): value is TimerSource => value === 'operator' || value === 'agents' || value === 'off'
const isSessionMode = (value: unknown): value is SessionTimerMode => SESSION_TIMER_MODES.some((mode) => mode === value)

/** Changes this page made that storage refused (private mode, quota): kept in memory on top of what is stored. */
let unsaved: Partial<WindowPreferences> = {}

/** The window's preferences now: what is stored, and this page's changes storage refused. */
export function readPreferences(): WindowPreferences {
  return { ...storedPreferences(), ...unsaved }
}

function storedPreferences(): WindowPreferences {
  try {
    const stored = JSON.parse(localStorage.getItem(KEY) ?? '{}') ?? {}
    return {
      titleScale: isScale(stored.titleScale) ? stored.titleScale : defaults.titleScale,
      tabsScale: isScale(stored.tabsScale) ? stored.tabsScale : defaults.tabsScale,
      projectTimer: isSource(stored.projectTimer) ? stored.projectTimer : defaults.projectTimer,
      totalTimer: isSource(stored.totalTimer) ? stored.totalTimer : defaults.totalTimer,
      showSessionTimer: stored.showSessionTimer !== false,
      clockZones: Array.isArray(stored.clockZones) ? [...new Set<string>(stored.clockZones.filter(isZone))].slice(0, MAX_ZONES) : defaults.clockZones,
      sessionTimerMode: isSessionMode(stored.sessionTimerMode) ? stored.sessionTimerMode : defaults.sessionTimerMode,
      timerSound: stored.timerSound !== false,
    }
  } catch { return defaults }
}

export function useWindowPreferences() {
  const [prefs, setPrefs] = useState(readPreferences)
  useEffect(() => {
    const sync = (event: StorageEvent) => { if (event.key === KEY) setPrefs(readPreferences()) }
    window.addEventListener('storage', sync)
    return () => window.removeEventListener('storage', sync)
  }, [])
  // Several parts of one window hold these (the title row's timer slot too): a change starts from what is
  // stored, and the others in this page hear of it as other windows do, through a storage event.
  const update = (change: Partial<WindowPreferences>) => {
    const next = { ...readPreferences(), ...change }
    try {
      localStorage.setItem(KEY, JSON.stringify(next))
      unsaved = {}
    } catch {
      // Private mode or a full quota: the change holds for this page.
      unsaved = { ...unsaved, ...change }
    }
    setPrefs(next)
    window.dispatchEvent(new StorageEvent('storage', { key: KEY }))
  }
  return { prefs, update }
}

type SettingValue = number | boolean | string
const resourceLevels = [
  { name: 'green', label: 'Green resource level' },
  { name: 'yellow', label: 'Yellow resource level' },
  { name: 'red', label: 'Red resource level' },
] as const

function ResourceSettings() {
  const validation = useFormValidation()
  const values = useSettingsValues()
  const client = useQueryClient()
  const [saving, setSaving] = useState(false)
  const [failed, setFailed] = useState(false)
  const yellow = Number(values?.['terminal.resource_yellow'] ?? 75)
  const red = Number(values?.['terminal.resource_red'] ?? 90)
  const [thresholds, setThresholds] = useState<{ yellow: string; red: string }>()
  const yellowInput = thresholds?.yellow ?? String(yellow)
  const redInput = thresholds?.red ?? String(red)
  const update = async (change: Record<string, SettingValue>) => {
    setSaving(true)
    setFailed(false)
    try {
      await saveSettings(change)
      await client.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY })
      return true
    } catch {
      setFailed(true)
      return false
    } finally { setSaving(false) }
  }
  const checkbox = (key: string, label: string) => (
    <label key={key} className="flex items-center gap-6">
      <input type="checkbox" checked={values?.[key] !== false} onChange={(event) => void update({ [key]: event.target.checked })} />
      {label}
    </label>
  )
  return (
    <fieldset className="grid gap-6 m-0 p-0 border-0 min-w-0" disabled={saving || !values}>
      <legend className="mb-4 font-semibold">{t('System resources')}</legend>
      {checkbox('terminal.resource_meter', t('Show system resources'))}
      {checkbox('terminal.resource_color', t('Show resource levels in colour'))}
      {resourceLevels.map(({ name, label }) => checkbox(`terminal.resource_${name}_enabled`, t(label)))}
      <form noValidate onChange={validation.clear} className="grid gap-6" onSubmit={(event) => {
        event.preventDefault()
        if (!validation.validate(event.currentTarget)) return
        void update({ 'terminal.resource_yellow': Number(yellowInput), 'terminal.resource_red': Number(redInput) })
          .then((ok) => { if (ok) setThresholds(undefined) })
      }}>
        <label className="flex justify-between items-center gap-6">{t('Yellow threshold (%)')}
          <input {...validation.field('yellow')} className="w-[56px] rounded-input bg-surface px-4" type="number" required min={0} max={Number(redInput) - 1} value={yellowInput}
            onChange={(event) => setThresholds({ yellow: event.target.value, red: redInput })} />
        </label>
        {validation.errorFor('yellow')}
        <label className="flex justify-between items-center gap-6">{t('Red threshold (%)')}
          <input {...validation.field('red')} className="w-[56px] rounded-input bg-surface px-4" type="number" required min={Number(yellowInput) + 1} max={100} value={redInput}
            onChange={(event) => setThresholds({ red: event.target.value, yellow: yellowInput })} />
        </label>
        {validation.errorFor('red')}
        <button type="submit" className="aq-btn line self-start" disabled={!thresholds}>{t('Save thresholds')}</button>
      </form>
      {failed && <p role="alert" className="m-0">{t('Could not save settings.')}</p>}
    </fieldset>
  )
}

function Choice<T extends string | number>({ label, value, options, onChange }: { label: string; value: T; options: ReadonlyArray<readonly [T, string]>; onChange: (value: T) => void }) {
  return (
    <label className="grid gap-4">
      {label}
      <select className="min-w-0 h-[24px] rounded-input bg-surface px-4" value={value}
        onChange={(event) => { const option = options.find(([key]) => String(key) === event.target.value); if (option) onChange(option[0]) }}>
        {options.map(([key, text]) => <option key={key} value={key}>{text}</option>)}
      </select>
    </label>
  )
}

function Section({ label, children }: { label: string; children: ReactNode }) {
  return <details className="border-t border-border-subtle pt-8"><summary className="cursor-pointer font-medium">{label}</summary><div className="grid gap-8 pt-8">{children}</div></details>
}

function ClipboardSetting() {
  const key = 'terminal.program_clipboard'
  const values = useSettingsValues()
  const client = useQueryClient()
  const mutation = useMutation({
    mutationFn: (value: string) => saveSettings({ [key]: value }),
    onSuccess: () => client.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY }),
  })
  return (
    <fieldset className="grid gap-6 m-0 p-0 border-0" disabled={!values || mutation.isPending}>
      <Choice label={t('Programs may write to the clipboard (OSC 52)')} value={String(values?.[key] ?? 'block')}
        options={[[ 'block', t('Block') ], [ 'ask', t('Ask first') ], [ 'allow', t('Allow') ]]} onChange={(value) => mutation.mutate(value)} />
      {mutation.isError && <p role="alert" className="m-0">{t('Could not save settings.')}</p>}
    </fieldset>
  )
}

/** The session counter on the right, and what the time square's two lines count. */
function TimerSettings({ prefs, update }: ReturnType<typeof useWindowPreferences>) {
  const sources = [['operator', t('My work time')], ['agents', t('Agent work time')], ['off', t('off')]] as const
  return (
    <div className="grid gap-8">
      <label className="flex items-center gap-6"><input type="checkbox" checked={prefs.showSessionTimer} onChange={(event) => update({ showSessionTimer: event.target.checked })} />{t('Session timer')}</label>
      <Choice label={t('Total timer')} value={prefs.totalTimer} options={sources} onChange={(totalTimer) => update({ totalTimer })} />
      <Choice label={t('Project timer')} value={prefs.projectTimer} options={sources} onChange={(projectTimer) => update({ projectTimer })} />
    </div>
  )
}

/** What the session-timer place shows, and whether its calls sound (tk_79327ab4). */
function SessionTimerSettings({ prefs, update }: ReturnType<typeof useWindowPreferences>) {
  const modes = [['auto', t('Auto')], ['timer', t('Timer')], ['alarm', t('Alarm')], ['pomo', t('Pomodoro')], ['sport', t('Sport')]] as const
  return (
    <>
      <Choice label={t('Session timer shows')} value={prefs.sessionTimerMode} options={modes} onChange={(sessionTimerMode) => update({ sessionTimerMode })} />
      <label className="flex items-center gap-6"><input type="checkbox" checked={prefs.timerSound} onChange={(event) => update({ timerSound: event.target.checked })} />{t('Sound when a timer or alarm calls')}</label>
    </>
  )
}

export function WindowSettings({ prefs, update, instant, setInstant, mode, setMode, keys, onClose, native }: ReturnType<typeof useWindowPreferences> & {
  instant: boolean; setInstant: (value: boolean) => void; mode: 'outward' | 'inward'; setMode: (mode: 'outward' | 'inward') => void
  keys: ReactNode; onClose: () => void; native: boolean
}) {
  const sizes = [[1, t('Default')], [1.5, '⅔'], [2, '½']] as const
  return (
    <div className="flex h-full min-h-0 flex-col text-12" data-nodrag>
      <div className="flex shrink-0 items-center justify-between gap-4 border-b border-border-subtle px-10 py-4">
        <strong>{t('Window settings')}</strong>
        <button type="button" className="aq-btn icon" autoFocus aria-label={t('Close window settings')} onClick={onClose}><X size={14} /></button>
      </div>
      <div className="aq-scroll min-h-0 grid gap-10 p-10">
        {native && <div className="grid gap-2" role="radiogroup" aria-label={t('Sidebars open')}>
          {(['inward', 'outward'] as const).map((value) => (
            <button key={value} type="button" className="aq-btn line justify-start" role="radio" aria-checked={mode === value} data-on={mode === value} onClick={() => setMode(value)}>
              {value === 'inward' ? t('Open sidebars inward') : t('Open sidebars outward')}
            </button>
          ))}
        </div>}
        <label className="flex items-center gap-6"><input type="checkbox" checked={instant} onChange={(event) => setInstant(event.target.checked)} />{t('Instant motion')}</label>
        <Choice label={t('Title row height')} value={prefs.titleScale} options={sizes} onChange={(titleScale) => update({ titleScale })} />
        <Choice label={t('Tab row height')} value={prefs.tabsScale} options={sizes} onChange={(tabsScale) => update({ tabsScale })} />
        <Section label={t('Colour scheme')}><SchemePicker columns={2} /></Section>
        <Section label={t('Keys')}>{keys}</Section>
        <Section label={t('System resources')}><ResourceSettings /></Section>
        <Section label={t('Clipboard')}><ClipboardSetting /></Section>
        <Section label={t('Status strip on the tabs')}><StripSettingsRows /></Section>
        <Section label={t('Clock')}>
          <ZoneEditor zones={prefs.clockZones} onZones={(clockZones) => update({ clockZones })} />
        </Section>
        <Section label={t('Timers')}>
          <TimerSettings prefs={prefs} update={update} />
          <SessionTimerSettings prefs={prefs} update={update} />
        </Section>
      </div>
    </div>
  )
}
