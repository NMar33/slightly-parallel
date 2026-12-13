import { afterEach, describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

import { loadDictionaries, setLangForTests } from '../../i18n'
import type { Result } from './data'
import { ResultView } from './ResultView'

afterEach(() => { setLangForTests('en') })

describe('ResultView null handling (tk_075170f1)', () => {
  it('renders no data instead of 0 in BarChart', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const r: Result = {
      columns: [{ name: 'project', type: 'VARCHAR' }, { name: 'commits', type: 'INTEGER' }],
      rows: [['alpha', 3], ['beta', null]],
      truncated: false,
      ms: 2,
    }
    render(<ResultView r={r} force="bars" />)
    expect(screen.getByText('нет данных')).toBeTruthy()
    expect(screen.queryByText('0')).toBeNull()
  })

  it('renders no data when all TimeChart values are null and leaves gaps otherwise', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const allNull: Result = {
      columns: [{ name: 'day', type: 'DATE' }, { name: 'commits', type: 'INTEGER' }],
      rows: [['2026-09-01', null], ['2026-09-02', null]],
      truncated: false,
      ms: 1,
    }
    const { rerender, container } = render(<ResultView r={allNull} force="bars" />)
    expect(screen.getByText('нет данных')).toBeTruthy()
    expect(container.querySelectorAll('rect').length).toBe(0)

    const partial: Result = {
      columns: [{ name: 'day', type: 'DATE' }, { name: 'commits', type: 'INTEGER' }],
      rows: [['2026-09-01', 2], ['2026-09-02', null], ['2026-09-03', 4]],
      truncated: false,
      ms: 1,
    }
    rerender(<ResultView r={partial} force="bars" />)
    // Only the two non-null days draw bars.
    expect(container.querySelectorAll('rect').length).toBe(2)

    rerender(<ResultView r={partial} force="line" />)
    // Split around the null gap into two isolated non-null points (no line dropping to 0).
    expect(container.querySelectorAll('circle').length).toBe(2)
    expect(container.querySelectorAll('path').length).toBe(0)
  })

  it('marks null Heatmap cells as missing and shows no data on hover', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const r: Result = {
      columns: [
        { name: 'weekday', type: 'VARCHAR' },
        { name: 'hour', type: 'INTEGER' },
        { name: 'commits', type: 'INTEGER' },
      ],
      rows: [
        ['Mon', 10, 4], ['Mon', 11, null],
        ['Tue', 10, 2], ['Tue', 11, 0],
      ],
      truncated: false,
      ms: 1,
    }
    const { container } = render(<ResultView r={r} force="grid" />)
    const missing = container.querySelectorAll('[data-missing="true"]')
    expect(missing.length).toBe(1)
    fireEvent.mouseEnter(missing[0]!)
    expect(screen.getByText(/Mon · 11: нет данных/)).toBeTruthy()
  })

  it('shows no data for a null single-number result', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const r: Result = {
      columns: [{ name: 'commits', type: 'INTEGER' }],
      rows: [[null]],
      truncated: false,
      ms: 1,
    }
    render(<ResultView r={r} force="number" />)
    expect(screen.getByText('нет данных')).toBeTruthy()
  })
})
