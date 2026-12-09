/**
 * The clock square in the title row, after the resource meter: the time
 * (HH:MM, 24 h) over the short date, drawn like the resource meter. Hover,
 * focus or a click opens its card, the resource meter's popup: the time
 * with seconds, the full date, and the extra time zones the window keeps
 * (the window preference `clockZones`), each as «label · HH:MM · ±N h, same
 * day / ±1 day». A click opens the clock's panel instead (detail/: the
 * month of the operator's work, the zones at a chosen hour). The square
 * turns over once a minute; the seconds tick only while the card is open.
 * The arithmetic lives in lib/zoneTime.
 */

import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { X } from 'lucide-react'

import { Live, useMinute } from '../../../lib/clock'
import { COMMON_ZONES, allZones, utcOffset, dayMonthIn, fullDate, hoursApart, hoursMinutes, hoursMinutesSeconds, zoneDistance, zoneLabel } from '../../../lib/zoneTime'
import { t, tc, tn } from '../../../i18n/scope/aqua'
import { Item, SquareLines, TITLE_SQUARE, TitlePopover, walkItems } from './parts'
import { toggleDetail, useDetail } from './detail/detailStore'

/**
 * The common zones' cities in the interface language. The platform names a
 * zone by its country where the country has one zone (Intl «shortGeneric»:
 * Tokyo is «Япония»), so only these are translated; any other zone keeps
 * the city of its id.
 */
const CITY: Partial<Record<string, () => string>> = {
  'Europe/London': () => tc('city', 'London'), 'Europe/Berlin': () => tc('city', 'Berlin'), 'Europe/Moscow': () => tc('city', 'Moscow'),
  'Asia/Dubai': () => tc('city', 'Dubai'), 'Asia/Kolkata': () => tc('city', 'Kolkata'), 'Asia/Singapore': () => tc('city', 'Singapore'),
  'Asia/Tokyo': () => tc('city', 'Tokyo'), 'Australia/Sydney': () => tc('city', 'Sydney'), 'America/New_York': () => tc('city', 'New York'),
  'America/Chicago': () => tc('city', 'Chicago'), 'America/Los_Angeles': () => tc('city', 'Los Angeles'), 'America/Sao_Paulo': () => tc('city', 'São Paulo'),
}

/** A zone's city, in the interface language where it is translated. */
export const cityOf = (zone: string) => CITY[zone]?.() ?? zoneLabel(zone)

/** The most zones a window keeps: the card stays a card. */
export const MAX_ZONES = 8
/** The rows a filter shows at most: the card stays a card. */
const ZONE_ROWS = 6

/** «+6 h, same day» · «−8 h, −1 day». */
export function distanceText(nowMs: number, zone: string): string {
  const { minutes, days } = zoneDistance(nowMs, zone)
  const apart = Math.abs(days)
  const day = days === 0 ? t('same day') : tn(apart, '{sign}{n} day', '{sign}{n} days', { sign: days > 0 ? '+' : '−' })
  return `${t('{n} h', { n: hoursApart(minutes) })}, ${day}`
}

/** The clock square: it turns over each minute; the card's seconds tick only while it is open. */
export function TitleClock({ zones, onZones }: { zones: readonly string[]; onZones: (zones: string[]) => void }) {
  const now = useMinute()
  const expanded = useDetail()?.kind === 'clock'
  const time = hoursMinutes(now)
  const date = dayMonthIn(now)
  return (
    <TitlePopover label={t('Clock')} hover wide className="text-secondary" data-title-clock
      onActivate={(from) => toggleDetail({ kind: 'clock' }, from)} control={(_open, activate) => (
      <button type="button" data-nodrag data-title-control className={`${TITLE_SQUARE} flex-col justify-center`}
        aria-label={`${t('Clock')} · ${time} · ${date}`} aria-haspopup="dialog" aria-expanded={expanded} onClick={activate}>
        <SquareLines top={time} small={date} />
      </button>
    )}>
      {() => <>
        <Live>{(ms) => <ClockNow nowMs={ms} />}</Live>
        <ZoneEditor zones={zones} onZones={onZones} />
      </>}
    </TitlePopover>
  )
}

function ClockNow({ nowMs }: { nowMs: number }) {
  return <>
    <div data-clock-big className="font-mono tabular-nums text-20">{hoursMinutesSeconds(nowMs)}</div>
    <div data-clock-full-date className="text-tertiary">{fullDate(nowMs)}</div>
  </>
}

/**
 * The window's extra zones: each with its time and distance, a remove
 * button, and a filtered select to add one. In the clock's card and in
 * Window settings › Clock. The times are read once a minute.
 */
export function ZoneEditor({ zones, onZones }: { zones: readonly string[]; onZones: (zones: string[]) => void }) {
  const now = useMinute()
  const box = useRef<HTMLDivElement>(null)
  // A zone removed from the keyboard: the focus goes to the next row's Remove, else the previous, else the filter.
  const refocusAt = useRef<number | null>(null)
  useEffect(() => {
    const at = refocusAt.current
    if (at === null) return
    refocusAt.current = null
    const removes = [...(box.current?.querySelectorAll<HTMLElement>('[data-zone-remove]') ?? [])]
    ;(removes[Math.min(at, removes.length - 1)] ?? box.current?.querySelector<HTMLElement>('[data-zone-filter]'))?.focus()
  }, [zones])
  const remove = (index: number, byKeyboard: boolean) => {
    if (byKeyboard) refocusAt.current = index
    onZones(zones.filter((_, i) => i !== index))
  }
  return (
    <div ref={box} className="contents">
      {zones.length ? (
        <ul className="m-0 p-0 list-none grid" aria-label={t('Time zones')}>
          {zones.map((zone, index) => (
            <li key={zone} data-clock-zone={zone} className="flex items-center gap-6 min-w-0">
              <span className="truncate" title={zone}>{cityOf(zone)}</span>
              <span className="ml-auto font-mono tabular-nums whitespace-nowrap">{hoursMinutes(now, zone)}</span>
              <span className="text-tertiary whitespace-nowrap">{distanceText(now, zone)}</span>
              <button type="button" data-zone-remove className="aq-btn icon shrink-0" aria-label={t('Remove {zone}', { zone: cityOf(zone) })}
                onClick={(event) => remove(index, event.detail === 0)}><X size={12} /></button>
            </li>
          ))}
        </ul>
      ) : <p className="m-0 text-tertiary">{t('Add a time zone to see its time here.')}</p>}
      {zones.length < MAX_ZONES && <AddZone zones={zones} onAdd={(zone) => onZones([...zones, zone])} />}
    </div>
  )
}

/**
 * One filter field; the zones that match are rows «City · UTC±H:MM», as a
 * menu's rows: a click or Enter adds one, the arrow keys walk them. With
 * nothing typed, a few common zones.
 */
function AddZone({ zones, onAdd }: { zones: readonly string[]; onAdd: (zone: string) => void }) {
  const every = useMemo(allZones, [])
  const now = useMinute()
  const [filter, setFilter] = useState('')
  const filterRef = useRef<HTMLInputElement>(null)
  const listId = useId()
  const shown = useMemo(() => {
    // Typed in either language: the id («Mosc», «europe/») or the city as shown («Моск»).
    // Spaces, hyphens and underscores are one separator, in the query and in the names alike («нью йорк», «new-york»).
    const plain = (text: string) => text.trim().toLowerCase().replace(/[\s_-]+/g, ' ')
    const typed = plain(filter)
    const matches = (zone: string) => plain(zone).includes(typed) || plain(cityOf(zone)).includes(typed)
    const pool = typed ? every.filter(matches) : COMMON_ZONES.filter((zone) => every.includes(zone))
    return pool.filter((zone) => !zones.includes(zone)).slice(0, ZONE_ROWS)
  }, [every, zones, filter])
  if (!every.length) return null
  const add = (zone: string) => { onAdd(zone); setFilter(''); filterRef.current?.focus() }
  return (
    <div className="grid gap-4 border-t border-border-subtle pt-8" onKeyDown={walkItems}>
      <input ref={filterRef} data-zone-filter role="combobox" aria-autocomplete="list" aria-controls={listId} aria-expanded={shown.length > 0} value={filter} onChange={(event) => setFilter(event.target.value)}
        onKeyDown={(event) => { if (event.key === 'Enter' && shown[0]) { event.preventDefault(); add(shown[0]) } }}
        className="min-w-0 h-[24px] rounded-input bg-surface px-4" placeholder={t('Add a time zone: city')} aria-label={t('Add a time zone')} />
      <div role="listbox" id={listId} aria-label={t('Time zones to add')} className="flex flex-col">
        {shown.map((zone) => (
          <Item key={zone} role="option" onClick={() => add(zone)}>
            <span className="truncate">{cityOf(zone)}</span>
            <span className="ml-auto font-mono tabular-nums aq-ink3">{utcOffset(now, zone)}</span>
          </Item>
        ))}
        {!shown.length && <span className="px-8 aq-ink3">{t('No zone matches.')}</span>}
      </div>
    </div>
  )
}
