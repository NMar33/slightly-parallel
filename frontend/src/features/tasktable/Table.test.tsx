import { afterEach, describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

import { loadDictionaries, setLangForTests } from '../../i18n'
import type { Row } from './model'
import { TaskTable, useTablePrefs } from './Table'

afterEach(() => { setLangForTests('en') })

function Harness() {
  const [prefs, set] = useTablePrefs()
  return <TaskTable rows={[]} prefs={{ ...prefs, columns: ['status', 'priority'] }} set={set} onOpen={() => {}} sprints={{}} />
}

const makeRow = (over: Partial<Row>): Row => ({
  id: 'tk_1', title: 'Task', project: 'p', status: 'done', done: true, sprint_id: '',
  created: '', first: '', done_at: '', lead_hours: null, work_hours: null,
  messages: 2, chats: 1, minutes: 5, agents: [], commits: 0, files: 0, add: 0, del: 0,
  closed: '', stretch: 'done', reopened: 0, reports: 0,
  priority: '', assignee: '', impact: '', effort: '', tags: [], lane: '', due: '',
  starred: false, archived: false, age_days: null, in_status_days: null, status_since: '',
  moves: 0, edits: 0, named_in: 1, activity: [],
  ...over,
})

describe('the task table\'s column headings', () => {
  it('keep the keyboard on the heading that was pressed to sort', () => {
    render(<Harness />)
    const before = screen.getByRole('button', { name: 'Status' })
    before.focus()
    fireEvent.click(before)
    // Sorted by it now — and it is the same button, still holding the focus.
    const after = screen.getByRole('button', { name: 'Status' })
    expect(after).toBe(before)
    expect(document.activeElement).toBe(after)
    fireEvent.click(after)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Status' }))
  })

  it('shows no data for null Git fields and incomplete repository totals (tk_075170f1)', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    const rows: Row[] = [
      makeRow({ id: 'tk_1', title: 'Unworked', stretch: 'none', commits: 0, files: 0, add: 0, del: 0 }),
      makeRow({ id: 'tk_2', title: 'Git failed', commits: null, files: null, add: null, del: null }),
    ]
    const { container } = render(
      <TaskTable
        rows={rows}
        prefs={{ columns: ['commits', 'files', 'lines'], dense: false, totals: true, sort: { id: 'title', desc: false } }}
        set={() => {}}
        onOpen={() => {}}
        sprints={{}}
      />,
    )
    const footerCells = [...container.querySelectorAll('tfoot td')].slice(1).map((td) => td.textContent)
    expect(footerCells).toEqual(['нет данных', 'нет данных', 'нет данных'])
    expect(screen.getAllByText('нет данных').length).toBeGreaterThanOrEqual(6)
  })
})
