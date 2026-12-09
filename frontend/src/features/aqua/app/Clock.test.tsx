import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { useState } from 'react'

import { setLangForTests } from '../../../i18n'
import { TitleClock, ZoneEditor } from './Clock'
import { closeDetail, settleDetail, useDetail } from './detail/detailStore'

// 2026-12-06 21:30 UTC: 00:30 on the 7th in Moscow, 06:30 on the 7th in Tokyo, 16:30 on the 6th in New York.
const NOW = Date.UTC(2026, 11, 6, 21, 30, 15)
const zone = process.env.TZ
// The machine's clock and zone, as the window reads them: Moscow at NOW.
beforeAll(() => { process.env.TZ = 'Europe/Moscow' })
afterAll(() => { if (zone === undefined) delete process.env.TZ; else process.env.TZ = zone })
beforeEach(() => { vi.useFakeTimers({ now: NOW, toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] }) })
afterEach(() => { cleanup(); vi.useRealTimers() })

describe('the clock in the title row', () => {
  it('shows the square, opens the card with two zones, adds and removes zones', () => {
    const onZones = vi.fn()
    render(<TitleClock zones={['Asia/Tokyo', 'America/New_York']} onZones={onZones} />)
    const button = screen.getByRole('button', { name: /^Clock/ })
    expect(button.querySelector('[data-square-top]')?.textContent).toBe('00:30')
    expect(button.querySelector('[data-square-small]')?.textContent).toBe('7 Dec')
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()

    fireEvent.mouseEnter(button)
    fireEvent.mouseLeave(button.parentElement!)
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()
    fireEvent.mouseEnter(button)
    const card = screen.getByRole('group', { name: 'Clock' })
    expect(card.querySelector('[data-clock-big]')?.textContent).toBe('00:30:15')
    expect(card.querySelector('[data-clock-full-date]')?.textContent).toBe('Monday, 7 December 2026')
    const rows = within(card).getAllByRole('listitem').map((li) => li.textContent)
    expect(rows).toEqual(['Tokyo06:30+6 h, same day', 'New York16:30−8 h, −1 day'])

    fireEvent.click(within(card).getByRole('button', { name: 'Remove Tokyo' }))
    expect(onZones).toHaveBeenLastCalledWith(['America/New_York'])

    // Before anything is typed, a few common zones as rows «City · UTC±H:MM» (not the first id of the list).
    const offered = () => within(card).getAllByRole('option').map((r) => r.textContent)
    expect(offered()[0]).toBe('LondonUTC+0:00')
    expect(offered()).not.toContain('Asia/Tokyo')
    const filter = within(card).getByLabelText('Add a time zone')
    fireEvent.change(filter, { target: { value: 'sao paulo' } })
    expect(offered()).toEqual(['São PauloUTC−3:00'])
    // Enter adds the first match; a click adds a row.
    fireEvent.keyDown(filter, { key: 'Enter' })
    expect(onZones).toHaveBeenLastCalledWith(['Asia/Tokyo', 'America/New_York', 'America/Sao_Paulo'])
    fireEvent.change(filter, { target: { value: 'dubai' } })
    fireEvent.click(within(card).getByRole('option', { name: /^Dubai/ }))
    expect(onZones).toHaveBeenLastCalledWith(['Asia/Tokyo', 'America/New_York', 'Asia/Dubai'])
    // Arrow keys walk the rows, as in the window's menus.
    fireEvent.change(filter, { target: { value: 'america/' } })
    fireEvent.keyDown(filter, { key: 'ArrowDown' })
    expect(document.activeElement).toBe(within(card).getAllByRole('option')[0])

    // The filter keeps the focus for the next zone; Escape closes the card.
    act(() => filter.focus())
    expect(document.activeElement).toBe(filter)
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()
    // The focus goes back to the clock's own button, and that does not open the card again.
    expect(document.activeElement).toBe(button)
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()
  })

  it('opens the clock\'s panel on a click instead of pinning its card; a second click closes it', () => {
    function Shown() { return <span data-testid="shown">{useDetail()?.kind ?? 'none'}</span> }
    render(<><TitleClock zones={[]} onZones={() => {}} /><Shown /></>)
    const button = screen.getByRole('button', { name: /^Clock/ })
    expect(button).toHaveAttribute('aria-haspopup', 'dialog')
    fireEvent.mouseEnter(button)
    fireEvent.click(button)
    expect(screen.getByTestId('shown').textContent).toBe('clock')
    expect(button).toHaveAttribute('aria-expanded', 'true')
    expect(screen.queryByRole('group', { name: 'Clock' })).toBeNull()
    fireEvent.click(button)
    expect(screen.getByTestId('shown').textContent).toBe('none')
    act(() => closeDetail('yield'))
    settleDetail(() => {})
  })

  it('says how to add a zone when the list is empty', () => {
    render(<TitleClock zones={[]} onZones={() => {}} />)
    fireEvent.mouseEnter(screen.getByRole('button', { name: /^Clock/ }))
    expect(screen.getByText('Add a time zone to see its time here.')).toBeTruthy()
    expect(screen.queryByRole('list', { name: 'Time zones' })).toBeNull()
  })

  it('moves the focus to the next Remove when a zone is removed from the keyboard, else the previous, else the filter', () => {
    function Editor() {
      const [zones, setZones] = useState<string[]>(['Asia/Tokyo', 'America/New_York', 'Europe/Berlin'])
      return <ZoneEditor zones={zones} onZones={setZones} />
    }
    render(<Editor />)
    const remove = (name: string) => screen.getByRole('button', { name: `Remove ${name}` })
    act(() => remove('New York').focus())
    fireEvent.click(remove('New York'), { detail: 0 })
    expect(document.activeElement).toBe(remove('Berlin'))
    fireEvent.click(remove('Berlin'), { detail: 0 })
    expect(document.activeElement).toBe(remove('Tokyo'))
    fireEvent.click(remove('Tokyo'), { detail: 0 })
    expect(document.activeElement).toBe(screen.getByLabelText('Add a time zone'))
  })

  it('is a combobox: the filter controls a listbox of zones a screen reader hears', () => {
    render(<ZoneEditor zones={[]} onZones={() => {}} />)
    const filter = screen.getByLabelText('Add a time zone')
    // A combobox: the filter field controls a listbox of options.
    const list = screen.getByRole('listbox', { name: 'Time zones to add' })
    expect(filter.getAttribute('role')).toBe('combobox')
    expect(filter.getAttribute('aria-autocomplete')).toBe('list')
    expect(within(list).getAllByRole('option').length).toBeGreaterThan(0)
    expect(filter.getAttribute('aria-controls')).toBe(list.id)
    expect(filter.getAttribute('aria-expanded')).toBe('true')
    fireEvent.change(filter, { target: { value: 'nowhere-at-all' } })
    expect(filter.getAttribute('aria-expanded')).toBe('false')
  })

  it('names the common zones in the interface language and finds them by either spelling or the id', () => {
    setLangForTests('ru')
    try {
      render(<ZoneEditor zones={['Europe/Berlin', 'Asia/Ho_Chi_Minh']} onZones={() => {}} />)
      // Added zones: the same names as the picker's rows; a zone not in the list keeps its id's city.
      expect(screen.getByTitle('Europe/Berlin').textContent).toBe('Берлин')
      expect(screen.getByTitle('Asia/Ho_Chi_Minh').textContent).toBe('Ho Chi Minh')
      const filter = screen.getByLabelText('Добавить часовой пояс')
      const offered = () => screen.getAllByRole('option').map((r) => r.firstElementChild!.textContent)
      expect(offered()[0]).toBe('Лондон')
      for (const typed of ['Моск', 'Mosc', 'europe/moscow']) {
        fireEvent.change(filter, { target: { value: typed } })
        expect(offered(), typed).toContain('Москва')
      }
      // A space, a hyphen or an underscore are the same separator.
      for (const [typed, city] of [['нью йорк', 'Нью-Йорк'], ['new york', 'Нью-Йорк'], ['лос-анджелес', 'Лос-Анджелес'], ['лос анджелес', 'Лос-Анджелес']]) {
        fireEvent.change(filter, { target: { value: typed } })
        expect(offered(), typed).toContain(city)
      }
    } finally { setLangForTests('en') }
  })
})
