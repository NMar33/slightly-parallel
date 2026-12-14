import { afterEach, describe, expect, it } from 'vitest'

import { loadDictionaries, setLangForTests } from '../i18n'
import { bytes, duration, eventTitle, health, type MonitorNow } from './monitor'

afterEach(() => { setLangForTests('en') })

describe('monitor words', () => {
  it('words sizes and spans the way a person reads them', () => {
    expect(bytes(512)).toBe('512 B')
    expect(bytes(1536 * 1024)).toBe('1.5 MB')
    expect(bytes(31 * 1024 ** 3)).toBe('31 GB')
    expect(bytes(null)).toBe('—')
    expect(duration(42)).toBe('42 s')
    expect(duration(90 * 60)).toBe('1 h 30 min')
    expect(duration(3 * 86400)).toBe('3 days')
  })

  it('leads with the worst thing going on', () => {
    const base = { enabled: true, open: [] } as unknown as MonitorNow
    expect(health(base)).toEqual({ word: 'All normal', tone: 'ok' })
    expect(health({ ...base, enabled: false })).toEqual({ word: 'Monitor off', tone: 'off' })
    const open = [
      { severity: 'warning', title: 'CPU busy' },
      { severity: 'critical', title: 'No connection' },
    ] as MonitorNow['open']
    expect(health({ ...base, open })).toEqual({ word: 'No connection', tone: 'critical' })
  })

  it('translates server monitor signals in Russian (tk_dd2efe9f)', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const base = { enabled: true, open: [] } as unknown as MonitorNow
    expect(health({
      ...base,
      open: [{ key: 'swap.growing', severity: 'warning', title: 'Swapping to disk' }] as MonitorNow['open'],
    })).toEqual({ word: 'Выгрузка в своп', tone: 'warning' })
    expect(eventTitle({ key: 'disk.low:/', title: 'Disk / almost full' })).toBe('Диск / почти полон')
    expect(eventTitle({ key: 'disk.filling:/data', title: 'Disk /data filling up' })).toBe('Диск /data заполняется')
    expect(eventTitle({ key: 'leak:node:42', title: 'Possible memory leak: node' })).toBe('Возможная утечка памяти: node')
    expect(eventTitle({ key: 'unusual.cpu', title: 'Unusual CPU' })).toBe('Необычная нагрузка CPU')
    expect(eventTitle({ title: 'Swapping to disk' })).toBe('Выгрузка в своп')

    // Every static Signal(..., "<title>", ...) emitted by backend/sysmon*.py must translate in Russian.
    const pyFiles = import.meta.glob<string>('../../../backend/backend/sysmon*.py', {
      eager: true, query: '?raw', import: 'default',
    })
    const src = Object.values(pyFiles).join('\n')
    const staticTitles = [...src.matchAll(/Signal\(\s*"[^"]+"\s*,\s*"[^"]+"\s*,\s*[^,]+,\s*"([^"]+)"/g)].map((m) => m[1]!)
    expect(staticTitles.length).toBeGreaterThanOrEqual(8)
    for (const title of staticTitles) {
      expect(eventTitle({ title }), `untranslated server signal: ${title}`).not.toBe(title)
    }
  })
})
