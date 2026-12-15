import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { asRow, MilestoneField, ROW_CHARS, ROW_MILESTONES } from './MilestoneField'
import type { MilestoneOption } from './types'

afterEach(cleanup)

const ten: MilestoneOption[] = Array.from({ length: 10 }, (_, i) => ({
  id: `ms_000${i}`, title: i === 4 ? 'Recipes with photos for every step' : `Demo milestone ${i}`, status: i < 3 ? 'reached' : 'planned', tasks: [], project: 'demo-kitchen',
}))

function Field({ start = '', onPick = () => undefined }: { start?: string; onPick?: (id: string) => void }) {
  const [value, setValue] = useState(start)
  return <MilestoneField milestones={ten} value={value} onChange={(id) => { onPick(id); setValue(id) }} />
}

const few = (titles: string[], reachedAt = -1): MilestoneOption[] =>
  titles.map((title, i) => ({ id: `ms_few${i}`, title, status: i === reachedAt ? 'reached' : 'planned', tasks: [], project: 'demo-kitchen' }))

function Few({ titles, start = '', onPick = () => undefined }: { titles: string[]; start?: string; onPick?: (id: string) => void }) {
  const [value, setValue] = useState(start)
  return <MilestoneField milestones={few(titles)} value={value} onChange={(id) => { onPick(id); setValue(id) }} />
}

describe('a few short milestones are a row of buttons', () => {
  it('draws up to three short ones as buttons: a click picks, the same click clears', () => {
    const onPick = vi.fn()
    render(<Few titles={['Bake the bread', 'Set the table']} onPick={onPick} />)
    expect(document.querySelector('[data-milestone-row]')).toBeTruthy()
    expect(document.querySelector('[data-milestone-field]')).toBeNull()
    const row = screen.getByRole('radiogroup', { name: 'Milestone' })
    expect(within(row).getAllByRole('radio').map((r) => r.textContent)).toEqual(['Bake the bread', 'Set the table'])
    fireEvent.click(within(row).getByRole('radio', { name: 'Set the table' }))
    expect(onPick).toHaveBeenLastCalledWith('ms_few1')
    expect(within(row).getByRole('radio', { name: 'Set the table' })).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(within(row).getByRole('radio', { name: 'Set the table' }))
    expect(onPick).toHaveBeenLastCalledWith('')
  })

  it('goes behind the field past three milestones, and past the row\'s width in characters', () => {
    const short = ['One', 'Two', 'Three']
    expect(short).toHaveLength(ROW_MILESTONES)
    expect(asRow(few(short))).toBe(true)
    expect(asRow(few([...short, 'Four']))).toBe(false)
    // Exactly at the width, then one character over; the word «reached» counts.
    const wide = ['a'.repeat(ROW_CHARS - 20), 'b'.repeat(10), 'c'.repeat(10)]
    expect(asRow(few(wide))).toBe(true)
    expect(asRow(few([wide[0] + 'x', wide[1]!, wide[2]!]))).toBe(false)
    expect(asRow(few(wide, 0))).toBe(false)
    expect(asRow([])).toBe(true)
  })

  it('is the row with three and the field with four, the pick kept and still changeable', () => {
    const { unmount } = render(<Few titles={['One', 'Two', 'Three']} start="ms_few1" />)
    expect(screen.getByRole('radio', { name: 'Two' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.queryByRole('button', { name: /^Milestone: / })).toBeNull()
    unmount()
    const onPick = vi.fn()
    render(<Few titles={['One', 'Two', 'Three', 'Four']} start="ms_few1" onPick={onPick} />)
    expect(screen.queryByRole('radio')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Milestone: Two' }))
    fireEvent.click(within(screen.getByRole('listbox', { name: 'Milestone' })).getByRole('button', { name: 'Four' }))
    expect(onPick).toHaveBeenCalledWith('ms_few3')
    expect(screen.getByRole('button', { name: 'Milestone: Four' })).toBeTruthy()
  })
})

describe('a row that does not fit its place', () => {
  // jsdom measures nothing: the place is 278 px wide here, the three buttons need 309.
  const sizes = (place: number, row: number) => {
    const own = (name: 'clientWidth' | 'scrollWidth', px: number) => vi.spyOn(HTMLElement.prototype, name, 'get').mockReturnValue(px)
    return [own('clientWidth', place), own('scrollWidth', row)]
  }
  afterEach(() => vi.restoreAllMocks())

  it('is the field with its list instead: no button of the row is left to reach', () => {
    sizes(278, 309)
    const onPick = vi.fn()
    render(<Few titles={['Weigh the fl A', 'Weigh the f B', 'Weigh the f C']} onPick={onPick} />)
    expect(screen.queryAllByRole('radio')).toHaveLength(0)
    expect(document.querySelector('[data-milestone-row]')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Milestone: none' }))
    fireEvent.click(within(screen.getByRole('listbox', { name: 'Milestone' })).getByRole('button', { name: 'Weigh the f C' }))
    expect(onPick).toHaveBeenCalledWith('ms_few2')
  })

  it('stays the row when the place holds it', () => {
    sizes(320, 309)
    render(<Few titles={['Weigh the fl A', 'Weigh the f B', 'Weigh the f C']} />)
    expect(screen.getAllByRole('radio')).toHaveLength(3)
    expect(screen.queryByRole('button', { name: /^Milestone: / })).toBeNull()
  })
})

describe('the milestone field of the task window', () => {
  it('shows the picked milestone alone, whatever their number', () => {
    render(<Field start="ms_0004" />)
    const field = document.querySelector<HTMLElement>('[data-milestone-field]')!
    expect(within(field).getAllByRole('button')).toHaveLength(1)
    expect(within(field).getByRole('button').textContent).toBe('Recipes with photos for every step')
    expect(screen.queryByRole('radio')).toBeNull()
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('opens a list with a search box: the reached ones folded, found by a search, one click picks', () => {
    const onPick = vi.fn()
    render(<Field onPick={onPick} />)
    fireEvent.click(screen.getByRole('button', { name: 'Milestone: none' }))
    const list = screen.getByRole('listbox', { name: 'Milestone' })
    // none + the seven still ahead; the three reached wait under their own line.
    expect(within(list).getAllByRole('option')).toHaveLength(8)
    const fold = within(list).getByRole('button', { name: /Reached · 3/ })
    expect(fold).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(fold)
    expect(within(list).getAllByRole('option')).toHaveLength(11)
    fireEvent.click(fold)
    expect(within(list).getAllByRole('option')).toHaveLength(8)
    const search = screen.getByRole('searchbox', { name: 'Find a milestone' })
    expect(document.activeElement).toBe(search)
    fireEvent.change(search, { target: { value: 'milestone 1' } })
    expect(within(list).getAllByRole('option').map((o) => o.textContent)).toEqual(['Demo milestone 1'])
    fireEvent.change(search, { target: { value: 'photos' } })
    fireEvent.click(within(list).getByRole('button', { name: 'Recipes with photos for every step' }))
    expect(onPick).toHaveBeenCalledWith('ms_0004')
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(screen.getByRole('button', { name: 'Milestone: Recipes with photos for every step' })).toBeTruthy()
  })

  it('folds the reached ones on a click while a search holds them open', () => {
    render(<Field />)
    fireEvent.click(screen.getByRole('button', { name: 'Milestone: none' }))
    const list = screen.getByRole('listbox', { name: 'Milestone' })
    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a milestone' }), { target: { value: 'milestone 1' } })
    const fold = within(list).getByRole('button', { name: /Reached · 1/ })
    expect(fold).toHaveAttribute('aria-expanded', 'true')
    expect(within(list).getAllByRole('option').map((o) => o.textContent)).toEqual(['Demo milestone 1'])
    fireEvent.click(fold)
    expect(fold).toHaveAttribute('aria-expanded', 'false')
    expect(within(list).queryAllByRole('option')).toHaveLength(0)
    fireEvent.click(fold)
    expect(within(list).getAllByRole('option')).toHaveLength(1)
    // Another search starts open again.
    fireEvent.click(fold)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a milestone' }), { target: { value: 'milestone 2' } })
    expect(within(list).getAllByRole('option').map((o) => o.textContent)).toEqual(['Demo milestone 2'])
  })

  it('closes its list on Escape without passing the key on, and clears the pick with «none»', () => {
    const outer = vi.fn()
    const onPick = vi.fn()
    render(<div onKeyDown={outer}><Field start="ms_0001" onPick={onPick} /></div>)
    const button = screen.getByRole('button', { name: /^Milestone: Demo milestone 1/ })
    expect(button.textContent).toContain('reached')
    fireEvent.click(button)
    // A pick among the reached ones opens them.
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(11)
    fireEvent.keyDown(screen.getByRole('searchbox', { name: 'Find a milestone' }), { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(outer).not.toHaveBeenCalled()
    expect(onPick).not.toHaveBeenCalled()
    fireEvent.click(button)
    fireEvent.click(within(screen.getByRole('listbox')).getByRole('button', { name: 'none' }))
    expect(onPick).toHaveBeenCalledWith('')
  })
})
