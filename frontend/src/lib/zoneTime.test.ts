import { afterEach, describe, expect, it } from 'vitest'

import { setLangForTests } from '../i18n'
import { COMMON_ZONES, dayMonthIn, fullDate, hoursApart, hoursMinutes, hoursMinutesSeconds, isZone, zoneDistance, zoneLabel, utcOffset } from './zoneTime'

// 2026-12-06 21:30:15 UTC: 00:30 on the 7th in Moscow, 06:30 on the 7th in Tokyo, 16:30 on the 6th in New York.
const NOW = Date.UTC(2026, 11, 6, 21, 30, 15)
const HERE = 'Europe/Moscow'

afterEach(() => setLangForTests('en'))

describe('the time in a time zone', () => {
  it('reads the wall clock and the short date there', () => {
    expect(hoursMinutes(NOW, HERE)).toBe('00:30')
    expect(hoursMinutesSeconds(NOW, HERE)).toBe('00:30:15')
    expect(hoursMinutes(NOW, 'America/New_York')).toBe('16:30')
    expect(dayMonthIn(NOW, HERE)).toBe('7 Dec')
    expect(dayMonthIn(NOW, 'America/New_York')).toBe('6 Dec')
    expect(fullDate(NOW, HERE)).toBe('Monday, 7 December 2026')
    expect(fullDate(NOW, 'America/New_York')).toBe('Sunday, 6 December 2026')
  })

  it('writes the short date in the interface language', () => {
    setLangForTests('ru')
    expect(dayMonthIn(NOW, 'America/New_York')).toBe('6 дек')
    expect(fullDate(NOW, HERE)).toBe('понедельник, 7 декабря 2026')
  })

  it('says how far a zone is, in hours and calendar days', () => {
    expect(zoneDistance(NOW, 'Asia/Tokyo', HERE)).toEqual({ minutes: 360, days: 0 })
    expect(zoneDistance(NOW, 'America/New_York', HERE)).toEqual({ minutes: -480, days: -1 })
    expect(zoneDistance(NOW, 'Asia/Kolkata', 'Europe/London')).toEqual({ minutes: 330, days: 1 })
    expect([360, -480, 330, 0].map(hoursApart)).toEqual(['+6', '−8', '+5:30', '±0'])
  })

  it('names and checks zones', () => {
    expect(zoneLabel('America/Argentina/Buenos_Aires')).toBe('Buenos Aires')
    expect(isZone('Asia/Tokyo')).toBe(true)
    expect(isZone('Mars/Olympus')).toBe(false)
    expect(isZone(3)).toBe(false)
  })

  it('writes a zone\'s offset from UTC, and offers known zones before anything is typed', () => {
    expect(utcOffset(NOW, 'Asia/Tokyo')).toBe('UTC+9:00')
    expect(utcOffset(NOW, 'Asia/Kolkata')).toBe('UTC+5:30')
    expect(utcOffset(NOW, 'America/New_York')).toBe('UTC−5:00')
    expect(COMMON_ZONES.every(isZone)).toBe(true)
  })
})
