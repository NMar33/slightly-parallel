import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render as draw, screen, waitFor, within } from '@testing-library/react'
import { type ReactElement } from 'react'
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { Toaster } from '../../components/primitives/Toast'
import { crumbsOf } from '../shell/crumbs'
import { CATALOG_BY_KEY } from '../sidebar/catalog'
import { cellCards, cellItems, excerptOf, TEXT_CUT, TEXT_WHOLE, type ControlCenterSnapshot } from './contract'
import Handover from './Handover'
import { snapshot, thread } from './testing/fixtures'

// These tests walk a page through many steps; alone each takes a second or two, and a full run on a busy
// machine is three times slower. Their limit is for a test that hangs, not for a slow machine.
vi.setConfig({ testTimeout: 20_000 })

type Sent = { path: string; body: Record<string, unknown> }
let sent: Sent[] = []
let answer: (path: string, body: Record<string, unknown>) => unknown = () => ({ ok: true, op_id: 'op_1' })
/** What the server holds now: a test changes it to play a task handed in again. */
let board: () => ControlCenterSnapshot = snapshot
let client = new QueryClient()
/** The project list of the server, and the reads of the Control Center as they were asked. */
let projects: string[] = []
let read: string[] = []

/** The server of these tests: the snapshot, a task's thread, and every write recorded as it was sent. */
beforeEach(() => {
  sent = []
  answer = () => ({ ok: true, op_id: 'op_1' })
  board = snapshot
  projects = []
  read = []
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^https?:\/\/[^/]+/, '')
    const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body ?? '{}')) as Record<string, unknown>
      sent.push({ path, body })
      return json(await answer(path, body))
    }
    if (path.startsWith('/api/control-center')) {
      const project = new URLSearchParams(path.split('?')[1]).get('project')
      read.push(path)
      const all = board()
      return json(project ? { ...all, cards: all.cards.filter((c) => c.project === project), batches: all.batches.filter((b) => b.project === project) } : all)
    }
    if (path === '/api/snapshot') return json({ projects: projects.map((code) => ({ code, name: code })) })
    const task = path.match(/^\/api\/tasks\/(tk_[0-9a-f]+)\/thread$/)
    if (task) return json(thread(task[1]!))
    // Four milestones: past a row of buttons, so the card's milestone field has its list.
    if (path.startsWith('/api/milestones')) return json({ milestones: ['Catalogue', 'Photos', 'Shopping list', 'Timers'].map((title, i) => ({ id: `ms_000${i}`, title, status: 'planned', tasks: [], project: 'demo-kitchen' })) })
    // The card tab reads the task itself.
    const row = path.match(/^\/api\/tasks\/(tk_[0-9a-f]+)(\?.*)?$/)
    if (row) return json({ metadata: { id: row[1], title: `Задача ${row[1]}`, project: 'demo-kitchen', status: 'review' }, description: 'Короткий текст.' })
    return json({ detail: 'not found' }, 404)
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const render = (ui: ReactElement) => draw(
  <QueryClientProvider client={client}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>,
)
const card = (id: string) => document.querySelector<HTMLElement>(`[data-card="${id}"]`)!
const ready = () => waitFor(() => expect(card('tk_0000a005')).toBeTruthy())
const posted = (suffix: string) => sent.filter((s) => s.path.endsWith(suffix))

describe('Control Center 3 × 3', () => {
  it('is the page /handover, named Control Center in the sidebar and the crumbs', () => {
    expect(CATALOG_BY_KEY.get('/handover')?.label).toBe('Control Center')
    expect(crumbsOf('/handover').at(-1)?.label).toBe('Control Center')
  })

  it('reads the snapshot into three thin columns, nine cells and a folded Internal row', async () => {
    render(<Handover webPage />)
    await ready()
    expect(screen.getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['To launch3', 'Doing2', 'To accept4'])
    expect(document.querySelectorAll('[data-cell]')).toHaveLength(9)
    expect(document.querySelectorAll('.cc3-folded')).toHaveLength(3)
    // My desk: a summary is one card, and the coordinator's question is not here.
    expect(card('nt_801aa001').querySelectorAll('[data-row]')).toHaveLength(3)
    expect(card('tk_0000a001')).toBeNull()
    expect(card('tk_0000a008')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Demo' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold Internal' }))
    expect(card('tk_2f6c9d04')).toBeTruthy()
  })

  it('answers a blocker with the picked options and each question\'s own comment, then takes it back', async () => {
    render(<Handover webPage />)
    await ready()
    const questions = card('tk_0000a005').querySelectorAll<HTMLElement>('[data-question]')
    expect(questions).toHaveLength(2)
    fireEvent.click(within(questions[0]!).getByRole('radio', { name: 'Не сохранять самому' }))
    fireEvent.click(within(questions[1]!).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(questions[1]!).getByRole('textbox'), { target: { value: 'лучше спрашивать один раз в день' } })
    expect(within(questions[0]!).queryByRole('textbox')).toBeNull()
    fireEvent.click(within(card('tk_0000a005')).getByRole('button', { name: 'Answer & Resume' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a005/verdict')).toHaveLength(1))
    expect(posted('/verdict')[0]!.body).toMatchObject({
      action: 'answer_and_resume', expected_submission_id: 'sub_0000a005',
      choice_answers: [{ question_id: 'q_v1', selected_indices: [1] }, { question_id: 'q_v2', selected_indices: [0] }],
      item_comments: [{ target_key: 'question:q_v2', comment: 'лучше спрашивать один раз в день' }],
    })
    await waitFor(() => expect(card('tk_0000a005')).toBeNull())
    fireEvent.click(screen.getByRole('button', { name: /^Undo/ }))
    await waitFor(() => expect(posted('/api/control-center/undo')).toHaveLength(1))
    expect(posted('/undo')[0]!.body).toMatchObject({ op_id: 'op_1', task_id: 'tk_0000a005' })
    await waitFor(() => expect(card('tk_0000a005')).toBeTruthy())
  })

  it('leaves a task in To do with a queue, marks #think, and sends comments with no decision', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(within(card('tk_0000a004')).getByRole('button', { name: 'P1' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a004/verdict')).toHaveLength(1))
    expect(posted('/api/tasks/tk_0000a004/verdict')[0]!.body).toMatchObject({ action: 'pause_to_todo', priority: 'p1' })
    fireEvent.click(within(card('tk_0000a006')).getByRole('button', { name: '#think' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a006/verdict')).toHaveLength(1))
    expect(posted('/api/tasks/tk_0000a006/verdict')[0]!.body).toMatchObject({ action: 'pause_to_todo', think: true, choice_answers: [{ question_id: 'q_sec', selected_indices: [0] }] })
    const question = card('tk_0000a007').querySelector<HTMLElement>('[data-question]')!
    fireEvent.click(within(question).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(question).getByRole('textbox'), { target: { value: 'порог две штуки' } })
    fireEvent.click(within(card('tk_0000a007')).getByRole('button', { name: 'Send comments (1)' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a007/comments')).toHaveLength(1))
    expect(posted('/comments')[0]!.body).toMatchObject({ comments: [{ target_key: 'question:q_hub', comment: 'порог две штуки' }] })
    expect(card('tk_0000a007')).toBeTruthy()
  })

  it('reads a summary in a window: a section accepted with its leftovers, the rest with one batch verdict', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(within(card('nt_801aa001')).getByRole('button', { name: 'Open note' }))
    const win = screen.getByRole('dialog')
    expect(win.querySelector('[data-overlay="note:nt_801aa001"]')).toBeTruthy()
    const section = win.querySelector<HTMLElement>('[data-section="tk_0000a001"]')!
    expect(section.querySelector('[data-task-text]')!.getAttribute('data-task-text')).toBe('cut')
    fireEvent.click(within(section).getByRole('checkbox', { name: 'Выровнять подписи фильтров' }))
    fireEvent.click(within(section).getByRole('radio', { name: '#think' }))
    const second = section.querySelector<HTMLElement>('[data-leftover="lf_2"]')!
    fireEvent.click(within(second).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(second).getByRole('textbox'), { target: { value: 'не сейчас' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Accept → Done' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a001/verdict')).toHaveLength(1))
    expect(posted('/verdict')[0]!.body).toMatchObject({
      action: 'accept_to_done', item_resolutions: [{ item_id: 'lf_1', resolution: 'think_task' }, { item_id: 'lf_2', resolution: 'none' }],
      item_comments: [{ target_key: 'leftover:lf_2', comment: 'не сейчас', batch_note_id: 'nt_801aa001' }],
    })
    await waitFor(() => expect(win.querySelector('[data-solved]')!.textContent).toContain('✓ 1 of 3 decided'))
    expect(card('nt_801aa001').querySelector('[data-progress]')!.textContent).toBe('✓ 1 / 3')
    answer = () => ({ op_id: 'op_batch', results: { tk_0000a002: { ok: true, op_id: 'op_a' }, tk_0000a003: { ok: true, op_id: 'op_b' } } })
    // The summary's own comment goes with every task of the batch verdict, and keeps the note it belongs to.
    const foot = win.querySelector<HTMLElement>('[data-foot]')!
    fireEvent.click(within(foot).getByRole('button', { name: /^Comment on: The whole summary/ }))
    fireEvent.change(within(foot).getByRole('textbox'), { target: { value: 'принимаю волну' } })
    fireEvent.click(within(win.querySelector<HTMLElement>('[data-foot]')!).getByRole('button', { name: 'Accept → Done: all 2' }))
    await waitFor(() => expect(posted('/api/tasks/batch-verdict')).toHaveLength(1))
    expect(posted('/batch-verdict')[0]!.body).toMatchObject({
      action: 'accept_to_done', items: [
        { task_id: 'tk_0000a002', expected_submission_id: 'sub_0000a002', item_comments: [{ target_key: 'batch:nt_801aa001', comment: 'принимаю волну', batch_note_id: 'nt_801aa001' }] },
        { task_id: 'tk_0000a003', expected_submission_id: 'sub_0000a003', item_comments: [{ target_key: 'batch:nt_801aa001', comment: 'принимаю волну', batch_note_id: 'nt_801aa001' }] },
      ],
    })
    await waitFor(() => expect(card('nt_801aa001')).toBeNull())
  })

  it('stacks note → task in one window with three tabs; Escape steps back, then closes', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(within(card('nt_801aa001')).getByRole('button', { name: 'Сдача каталога и шапки' }))
    const win = screen.getByRole('dialog')
    fireEvent.click(within(win.querySelector<HTMLElement>('[data-section="tk_0000a001"]')!).getByRole('button', { name: 'Details ▸' }))
    expect(win.querySelector('[data-overlay="task:tk_0000a001"]')).toBeTruthy()
    expect(within(win).getByRole('button', { name: 'Back to nt_801aa001' })).toBeTruthy()
    await waitFor(() => expect(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getAllByRole('radio').map((r) => r.textContent)).toEqual(['Review', 'Task Thread · 2', 'Task card']))
    const text = () => win.querySelector<HTMLElement>('[data-window] [data-task-text]')!
    expect(text().dataset.taskText).toBe('cut')
    fireEvent.click(within(text()).getByRole('button', { name: 'Show all' }))
    expect(text().textContent).toContain('сколько раз блюдо готовили')
    expect(win.querySelectorAll('[data-shot]')).toHaveLength(2)
    expect(win.querySelector('[data-foot="tk_0000a001"]')).toBeTruthy()
    fireEvent.click(within(win).getByRole('button', { name: 'Next task' }))
    expect(win.querySelector('[data-overlay="task:tk_0000a002"]')).toBeTruthy()
    fireEvent.click(within(win).getByRole('radio', { name: /^Task Thread/ }))
    await waitFor(() => expect(win.querySelector('[data-cut="nt_801aa001"]')).toBeTruthy())
    expect(win.querySelectorAll('[data-entry]')).toHaveLength(2)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.getByRole('dialog').querySelector('[data-overlay="note:nt_801aa001"]')).toBeTruthy()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('shows every open card on Coordinator and packs the ticked ones into a summary', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(screen.getByRole('radio', { name: /^Coordinator/ }))
    expect(card('tk_0000a008')).toBeTruthy()
    expect(card('tk_0000a001')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold Internal' }))
    fireEvent.click(within(card('tk_1a7e0b31')).getByRole('checkbox', { name: 'to a summary' }))
    // One summary is one project in one phase: a card of another project, or of another phase, cannot join.
    expect(within(card('tk_0000a006')).getByRole('checkbox', { name: 'to a summary' })).toBeDisabled()
    expect(within(card('tk_0000a008')).getByRole('checkbox', { name: 'to a summary' })).toBeDisabled()
    fireEvent.click(within(card('tk_0000a004')).getByRole('checkbox', { name: 'to a summary' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'The summary\'s title' }), { target: { value: 'Вопросы по каталогу' } })
    answer = () => ({ op_id: 'op_pack', note_id: 'nt_810aa003' })
    fireEvent.click(screen.getByRole('button', { name: 'Pack into a summary (2) → My desk' }))
    await waitFor(() => expect(posted('/api/control-center/batches')).toHaveLength(1))
    // An internal proposal and a critical question of one project: the summary asks for the higher attention.
    expect(posted('/batches')[0]!.body).toMatchObject({ title: 'Вопросы по каталогу', project: 'demo-kitchen', stage: 'to_launch', human_attention: 'critical', task_ids: ['tk_0000a004', 'tk_1a7e0b31'],
      sections: [{ task_id: 'tk_0000a004', slice_md: expect.stringContaining('Как показывать общий заголовок раздела') }, { task_id: 'tk_1a7e0b31', slice_md: expect.stringContaining('Добавить проверку') }] })
  })

  it('asks for the details of a delivery that has none and changes the attention level', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold Internal' }))
    fireEvent.click(within(card('tk_2f6c9d04')).getByRole('button', { name: 'Request details' }))
    await waitFor(() => expect(posted('/api/tasks/tk_2f6c9d04/comments')).toHaveLength(1))
    expect(posted('/comments')[0]!.body).toMatchObject({ request_details: true })
    fireEvent.change(within(card('tk_0000a004')).getByRole('combobox', { name: 'Attention level' }), { target: { value: 'may_need' } })
    await waitFor(() => expect(posted('/api/tasks/tk_0000a004/verdict')).toHaveLength(1))
    expect(posted('/api/tasks/tk_0000a004/verdict')[0]!.body).toMatchObject({ action: 'set_attention', human_attention: 'may_need' })
  })
})

describe('the task window on a page outside the Control Center', () => {
  it('is named "Edit task" on its card, as the editor\'s own window was, and by the task\'s id on Review', async () => {
    const { default: TaskWindow } = await import('./TaskWindow')
    const task = { id: 'tk_0000a005', title: 'Notes', project: 'demo-notes', status: 'todo', description: 'Короткий текст.' } as never
    render(<TaskWindow origin="board" projectCode="demo-notes" initialStatus="todo" existingTask={task} onClose={() => undefined} onSaved={() => undefined} />)
    const win = await screen.findByRole('dialog', { name: /Edit task/i })
    expect(win.querySelector('[data-window="tk_0000a005"]')!.getAttribute('data-tab')).toBe('card')
    expect(await within(win).findByLabelText('Title')).toHaveValue('Notes')
    fireEvent.click(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getByRole('radio', { name: 'Review' }))
    expect(await screen.findByRole('dialog', { name: 'tk_0000a005' })).toBeTruthy()
    await waitFor(() => expect(win.querySelectorAll('[data-question]')).toHaveLength(2))
  })

  it('opens on the tab the board\'s phase dot asked for, once', async () => {
    const { default: TaskWindow } = await import('./TaskWindow')
    sessionStorage.setItem('sp.taskWindow.initialTab', 'tk_0000a005:history')
    const task = { id: 'tk_0000a005', title: 'Notes', project: 'demo-notes', status: 'todo' } as never
    render(<TaskWindow origin="board" projectCode="demo-notes" initialStatus="todo" existingTask={task} onClose={() => undefined} onSaved={() => undefined} />)
    const win = await screen.findByRole('dialog', { name: 'tk_0000a005' })
    expect(win.querySelector('[data-window]')!.getAttribute('data-tab')).toBe('history')
    expect(sessionStorage.getItem('sp.taskWindow.initialTab')).toBeNull()
  })
})

describe('what the server really sends', () => {
  it('starts an open question on the agent\'s recommendation and sends it when nothing else is picked', async () => {
    render(<Handover webPage />)
    await ready()
    const first = card('tk_0000a005').querySelector<HTMLElement>('[data-question]')!
    expect(within(first).getByRole('radio', { name: /Да, каждые 30 с/ })).toHaveAttribute('aria-checked', 'true')
    // A question with no recommendation starts with nothing picked.
    fireEvent.click(screen.getByRole('radio', { name: /^Coordinator/ }))
    expect(within(card('tk_0000a008')).queryByRole('radio', { checked: true })).toBeNull()
    fireEvent.click(within(card('tk_0000a008')).getByRole('button', { name: 'Answer & Resume' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a008/verdict')).toHaveLength(1))
    expect(posted('/api/tasks/tk_0000a008/verdict')[0]!.body).toMatchObject({ choice_answers: [{ question_id: 'qc_1', selected_indices: [] }] })
  })

  it('keeps the record a comment was written on when it travels with a verdict', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(within(card('tk_0000a005')).getByRole('button', { name: 'tk_0000a005' }))
    const win = screen.getByRole('dialog')
    fireEvent.click(within(win).getByRole('radio', { name: /^Task Thread/ }))
    const record = await waitFor(() => { const el = win.querySelector<HTMLElement>('[data-entry="te_a1"]'); expect(el).toBeTruthy(); return el! })
    fireEvent.click(within(record).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(record).getByRole('textbox'), { target: { value: 'какой круг?' } })
    fireEvent.click(within(win).getByRole('radio', { name: 'Review' }))
    fireEvent.click(within(win.querySelector<HTMLElement>('[data-foot]')!).getByRole('button', { name: 'Answer & Resume' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a005/verdict')).toHaveLength(1))
    expect(posted('/verdict')[0]!.body).toMatchObject({ item_comments: [{ target_key: 'entry:te_a1', entry_id: 'te_a1', comment: 'какой круг?' }] })
  })

  it('opens a task named by a chip in a text on Review only when it waits for the operator', async () => {
    const { default: TaskWindow } = await import('./TaskWindow')
    const waiting = { id: 'tk_0000a005', title: 'Notes', status: 'doing', agent_state: { agent_status: 'review' } } as never
    const { unmount } = render(<TaskWindow origin="chip" projectCode="demo-notes" initialStatus="doing" existingTask={waiting} onClose={() => undefined} onSaved={() => undefined} />)
    expect((await screen.findByRole('dialog')).querySelector('[data-window]')!.getAttribute('data-tab')).toBe('review')
    unmount()
    // A handover from before the agent board: no agent state, a pending report.
    const legacy = { id: 'tk_0000a004', title: 'Old', status: 'doing', agent_done_by: 'cc-reporter', agent_done_at: '2026-12-01T10:00:00' } as never
    const old = render(<TaskWindow origin="chip" projectCode="demo-kitchen" initialStatus="doing" existingTask={legacy} onClose={() => undefined} onSaved={() => undefined} />)
    expect((await screen.findByRole('dialog')).querySelector('[data-window]')!.getAttribute('data-tab')).toBe('review')
    old.unmount()
    const idle = { id: 'tk_0000a007', title: 'Idle', status: 'todo' } as never
    render(<TaskWindow origin="chip" projectCode="demo-shop" initialStatus="todo" existingTask={idle} onClose={() => undefined} onSaved={() => undefined} />)
    expect((await screen.findByRole('dialog')).querySelector('[data-window]')!.getAttribute('data-tab')).toBe('card')
  })
})

describe('focus mode needs a window to fill', () => {
  it('is not offered on a comment in the grid; it is in a summary\'s window', async () => {
    render(<Handover webPage />)
    await ready()
    // The grid: a comment on a question, on the whole card.
    const question = card('tk_0000a005').querySelector<HTMLElement>('[data-question]')!
    fireEvent.click(within(question).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(question).getByRole('textbox'), { target: { value: 'прямо в сетке' } })
    expect(within(card('tk_0000a005')).queryAllByRole('button', { name: 'Focus mode' })).toHaveLength(0)
    fireEvent.click(within(card('tk_0000a004')).getByRole('button', { name: 'Comment on: The whole card' }))
    expect(screen.queryAllByRole('button', { name: 'Focus mode' })).toHaveLength(0)
    expect(document.querySelector('[data-focus-mode="on"]')).toBeNull()
    // The summary opened in a window: its comments have the mode, over that window.
    fireEvent.click(within(card('nt_801aa001')).getByRole('button', { name: 'Сдача каталога и шапки' }))
    const win = screen.getByRole('dialog')
    const section = win.querySelector<HTMLElement>('[data-section="tk_0000a002"]')!
    fireEvent.click(within(section).getAllByRole('button', { name: /^Comment on:/ })[0]!)
    const note = within(section).getByRole('textbox')
    fireEvent.click(within(section).getByRole('button', { name: 'Focus mode' }))
    expect(win.querySelector('[data-focus-mode="on"]')!.contains(note)).toBe(true)
    fireEvent.keyDown(note, { key: 'Escape' })
    expect(screen.getByRole('dialog')).toBe(win)
  })
})

describe('marks and moves that must not reach the wrong thing', () => {
  it('takes back the decision its own notification names, one request at a time', async () => {
    answer = (path) => ({ ok: true, op_id: path.includes('tk_0000a004') ? 'op_a' : 'op_b' })
    render(<><Handover webPage /><Toaster /></>)
    await ready()
    fireEvent.click(within(card('tk_0000a004')).getByRole('button', { name: 'P1' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a004/verdict')).toHaveLength(1))
    await waitFor(() => expect(screen.getByTitle('Ctrl+Z')).toBeEnabled())
    fireEvent.click(within(card('tk_0000a006')).getByRole('button', { name: '#think' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a006/verdict')).toHaveLength(1))
    await waitFor(() => expect(screen.getByTitle('Ctrl+Z')).toBeEnabled())
    const first = await waitFor(() => {
      const note = [...document.querySelectorAll<HTMLElement>('[data-sonner-toast]')].find((x) => x.textContent?.includes('tk_0000a004'))
      expect(note).toBeTruthy()
      return note!
    })
    let release = () => undefined as void
    const held = new Promise<void>((done) => { release = done })
    answer = async (path) => { if (path.endsWith('/undo')) await held; return { ok: true } }
    // The older notification takes back its own decision, not the newest one.
    fireEvent.click(within(first).getByRole('button', { name: 'Undo' }))
    await waitFor(() => expect(posted('/undo')).toHaveLength(1))
    expect(posted('/undo')[0]!.body).toMatchObject({ op_id: 'op_a', task_id: 'tk_0000a004' })
    // While that request is on its way, Ctrl+Z starts no second one.
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true })
    await new Promise((r) => setTimeout(r, 20))
    expect(posted('/undo')).toHaveLength(1)
    release()
    // Exactly the decision taken back is gone from the list: the other one is what is left.
    await waitFor(() => expect(screen.getByTitle('Ctrl+Z')).toBeEnabled())
    expect(screen.getByTitle('Ctrl+Z').textContent).toBe('Undo1')
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true })
    await waitFor(() => expect(posted('/undo')).toHaveLength(2))
    expect(posted('/undo')[1]!.body).toMatchObject({ op_id: 'op_b', task_id: 'tk_0000a006' })
    await waitFor(() => expect(screen.getByTitle('Ctrl+Z')).toBeDisabled())
  })

  it('keeps what was marked for one handing-in away from the next one of the same task', async () => {
    const again = (suffix: string) => () => {
      const now = snapshot()
      for (const c of now.cards) if (c.task_id === 'tk_0000a005' || c.task_id === 'tk_0000a006') c.submission_id += suffix
      return now
    }
    const question = (task: string, at: number) => card(task).querySelectorAll<HTMLElement>('[data-question]')[at]!
    render(<Handover webPage />)
    await ready()
    fireEvent.click(within(question('tk_0000a005', 0)).getByRole('radio', { name: 'Не сохранять самому' }))
    fireEvent.click(within(question('tk_0000a005', 1)).getByRole('button', { name: /^Comment on:/ }))
    fireEvent.change(within(question('tk_0000a005', 1)).getByRole('textbox'), { target: { value: 'про первую сдачу' } })
    fireEvent.click(within(card('tk_0000a006')).getByRole('checkbox', { name: 'Старые страницы' }))
    // The agent hands both tasks in again: the same question ids, a new submission.
    board = again('_next')
    await client.invalidateQueries()
    await waitFor(() => expect(within(question('tk_0000a005', 0)).getByRole('radio', { name: /Да, каждые 30 с/ })).toHaveAttribute('aria-checked', 'true'))
    expect(within(card('tk_0000a005')).queryByDisplayValue('про первую сдачу')).toBeNull()
    expect(within(card('tk_0000a006')).getByRole('checkbox', { name: 'Старые страницы' })).toHaveAttribute('aria-checked', 'false')
    // The first handing-in still holds its own marks.
    board = snapshot
    await client.invalidateQueries()
    await waitFor(() => expect(within(question('tk_0000a005', 0)).getByRole('radio', { name: 'Не сохранять самому' })).toHaveAttribute('aria-checked', 'true'))
    expect(within(question('tk_0000a005', 1)).getByRole('textbox')).toHaveValue('про первую сдачу')
    board = again('_next')
    await client.invalidateQueries()
    await waitFor(() => expect(within(question('tk_0000a005', 0)).getByRole('radio', { name: /Да, каждые 30 с/ })).toHaveAttribute('aria-checked', 'true'))
    fireEvent.click(within(card('tk_0000a005')).getByRole('button', { name: 'Answer & Resume' }))
    await waitFor(() => expect(posted('/api/tasks/tk_0000a005/verdict')).toHaveLength(1))
    const one = posted('/api/tasks/tk_0000a005/verdict')[0]!.body
    expect(one).toMatchObject({ expected_submission_id: 'sub_0000a005_next', choice_answers: [{ question_id: 'q_v1', selected_indices: [0] }, { question_id: 'q_v2', selected_indices: [0] }] })
    expect(one.item_comments).toBeUndefined()
    // The same for a decision on a whole cell.
    await waitFor(() => expect(screen.getByTitle('Ctrl+Z')).toBeEnabled())
    fireEvent.click(within(document.querySelector<HTMLElement>('[data-cell="to_launch:may_need"]')!).getByRole('button', { name: /^Launch all/ }))
    await waitFor(() => expect(posted('/api/tasks/batch-verdict')).toHaveLength(1))
    expect(posted('/batch-verdict')[0]!.body).toMatchObject({ items: [{ task_id: 'tk_0000a006', expected_submission_id: 'sub_0000a006_next', choice_answers: [{ question_id: 'q_sec', selected_indices: [0] }] }] })
  })

  it('keeps an unsaved edit of the task while another tab or a note is read', async () => {
    const { default: TaskWindow } = await import('./TaskWindow')
    const task = { id: 'tk_0000a001', title: 'Каталог', project: 'demo-kitchen', status: 'review', description: 'Короткий текст.' } as never
    render(<TaskWindow origin="board" projectCode="demo-kitchen" initialStatus="review" existingTask={task} onClose={() => undefined} onSaved={() => undefined} />)
    const win = await screen.findByRole('dialog', { name: /Edit task/i })
    const tab = (name: string | RegExp) => fireEvent.click(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getByRole('radio', { name }))
    fireEvent.change(await within(win).findByLabelText('Title'), { target: { value: 'Каталог в два списка' } })
    tab(/^Task Thread/)
    await waitFor(() => expect(win.querySelector('[data-entry="te_a1"]')).toBeTruthy())
    expect(within(win).getByLabelText('Title')).not.toBeVisible()
    tab('Task card')
    expect(within(win).getByLabelText('Title')).toBeVisible()
    expect(within(win).getByLabelText('Title')).toHaveValue('Каталог в два списка')
    // To the summary the task is packed in, and back.
    tab('Review')
    fireEvent.click((await within(win).findAllByRole('button', { name: 'nt_801aa001' }))[0]!)
    await waitFor(() => expect(win.querySelector('[data-overlay="note:nt_801aa001"]')).toBeTruthy())
    expect(within(win).getByLabelText('Title')).not.toBeVisible()
    fireEvent.click(win.querySelector<HTMLElement>('[data-back]')!)
    await waitFor(() => expect(win.querySelector('[data-overlay="task:tk_0000a001"]')).toBeTruthy())
    tab('Task card')
    expect(within(win).getByLabelText('Title')).toBeVisible()
    expect(within(win).getByLabelText('Title')).toHaveValue('Каталог в два списка')
  })
})

describe('the task window: tabs in its top bar, the task named on every tab, focus mode', () => {
  const open = async () => {
    const { default: TaskWindow } = await import('./TaskWindow')
    const task = { id: 'tk_0000a001', title: 'Каталог', project: 'demo-kitchen', status: 'review', description: 'Короткий текст.' } as never
    render(<TaskWindow origin="board" projectCode="demo-kitchen" initialStatus="review" existingTask={task} onClose={() => undefined} onSaved={() => undefined} />)
    const win = await screen.findByRole('dialog', { name: /Edit task/i })
    const tab = (name: string | RegExp) => fireEvent.click(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getByRole('radio', { name }))
    return { win, tab }
  }

  it('has the three tabs in the bar with the ×; the title and the text are read on Review and Task Thread only, the task is named on all three', async () => {
    const { win, tab } = await open()
    const bar = win.querySelector<HTMLElement>('.cc3-wintop')!
    expect(within(bar).getByRole('button', { name: 'Close' })).toBeTruthy()
    const tabs = within(bar).getByRole('radiogroup', { name: 'Task view' })
    expect(within(tabs).getAllByRole('radio').map((r) => r.textContent?.replace(/ · \d+$/, ''))).toEqual(['Review', 'Task Thread', 'Task card'])
    const named = () => [...win.querySelector('[data-window]')!.firstElementChild!.firstElementChild!.querySelectorAll('span')].map((x) => x.textContent).join(' ')
    const head = () => win.querySelector('[data-window] h2.text-20')
    // Task card: the editor's own fields hold the title and the text.
    expect(win.querySelector('[data-window]')!.getAttribute('data-tab')).toBe('card')
    expect(head()).toBeNull()
    expect(win.querySelector('[data-window] [data-task-text]')).toBeNull()
    expect(named()).toContain('tk_0000a001')
    expect(win.querySelector('[data-window] [data-status="review"]')!.textContent).toBe('Review')
    for (const name of ['Review', /^Task Thread/] as const) {
      tab(name)
      await waitFor(() => expect(head()?.textContent).toBe('Каталог рецептов'))
      expect(win.querySelector('[data-window] [data-task-text]')).toBeTruthy()
      expect(named()).toContain('tk_0000a001')
      expect(win.querySelector('[data-window] [data-status]')).toBeTruthy()
      // The tabs did not leave the bar.
      expect(within(bar).getByRole('radiogroup', { name: 'Task view' })).toBe(tabs)
    }
  })

  it('opens the description over the whole window and puts it back on Escape: the same field, its text and caret, the window and the edit of the title stay', async () => {
    const { win, tab } = await open()
    fireEvent.change(await within(win).findByLabelText('Title'), { target: { value: 'Каталог в два списка' } })
    const field = win.querySelector<HTMLTextAreaElement>('#task-desc')!
    // The box takes typing once the stored text was read into it.
    await waitFor(() => expect(field.readOnly).toBe(false))
    fireEvent.change(field, { target: { value: 'Длинный текст описания' } })
    field.focus()
    field.setSelectionRange(7, 7)
    expect(win.querySelector('[data-focus-mode="on"]')).toBeNull()
    fireEvent.click(within(win).getByRole('button', { name: 'Focus mode' }))
    const frame = win.querySelector<HTMLElement>('[data-focus-mode="on"]')!
    expect(frame.contains(field)).toBe(true)
    expect(win.querySelector('#task-desc')).toBe(field)
    expect(field).toHaveValue('Длинный текст описания')
    expect(document.activeElement).toBe(field)
    expect([field.selectionStart, field.selectionEnd]).toEqual([7, 7])
    fireEvent.change(field, { target: { value: 'Длинный текст описания, дописан в фокусе' } })
    // Tab stays in the mode: the field, its icon, the field again — never the window under it.
    fireEvent.keyDown(field, { key: 'Tab' })
    expect(document.activeElement).toBe(within(frame).getByRole('button', { name: 'Leave focus mode (Esc)' }))
    fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
    expect(document.activeElement).toBe(field)
    // Escape leaves the mode only.
    fireEvent.keyDown(field, { key: 'Escape' })
    expect(win.querySelector('[data-focus-mode="on"]')).toBeNull()
    expect(screen.getByRole('dialog')).toBe(win)
    expect(win.querySelector('#task-desc')).toBe(field)
    expect(field).toHaveValue('Длинный текст описания, дописан в фокусе')
    expect(within(win).getByLabelText('Title')).toHaveValue('Каталог в два списка')
    // The same icon leaves it too, and another tab does not lose what was typed in the mode.
    fireEvent.click(within(win).getByRole('button', { name: 'Focus mode' }))
    fireEvent.click(within(win).getByRole('button', { name: 'Leave focus mode (Esc)' }))
    expect(win.querySelector('[data-focus-mode="on"]')).toBeNull()
    tab(/^Task Thread/)
    await waitFor(() => expect(win.querySelector('[data-entry="te_a1"]')).toBeTruthy())
    tab('Task card')
    expect(win.querySelector('#task-desc')).toBe(field)
    expect(field).toHaveValue('Длинный текст описания, дописан в фокусе')
    expect(within(win).getByLabelText('Title')).toHaveValue('Каталог в два списка')
  })

  it('has the same mode on a comment in the thread and on the acceptance comment in Review', async () => {
    const { win, tab } = await open()
    tab(/^Task Thread/)
    await waitFor(() => expect(win.querySelector('[data-entry="te_a1"]')).toBeTruthy())
    const entry = within(win.querySelector<HTMLElement>('[data-entry="te_a1"]')!)
    fireEvent.click(entry.getByRole('button', { name: /^Comment on: Record of/ }))
    const note = entry.getByRole('textbox')
    fireEvent.change(note, { target: { value: 'какой круг?' } })
    fireEvent.click(entry.getByRole('button', { name: 'Focus mode' }))
    expect(win.querySelector('[data-focus-mode="on"]')!.contains(note)).toBe(true)
    fireEvent.keyDown(note, { key: 'Escape' })
    expect(win.querySelector('[data-focus-mode="on"]')).toBeNull()
    expect(screen.getByRole('dialog')).toBe(win)
    expect(entry.getByRole('textbox')).toBe(note)
    expect(note).toHaveValue('какой круг?')
    tab('Review')
    const foot = within(await waitFor(() => win.querySelector<HTMLElement>('[data-foot="tk_0000a001"]')!))
    fireEvent.click(foot.getByRole('button', { name: 'Comment on: The whole card' }))
    const word = foot.getByRole('textbox')
    fireEvent.change(word, { target: { value: 'принимаю, но поправьте подписи' } })
    fireEvent.click(foot.getByRole('button', { name: 'Focus mode' }))
    expect(win.querySelector('[data-focus-mode="on"]')!.contains(word)).toBe(true)
    fireEvent.keyDown(word, { key: 'Escape' })
    expect(win.querySelector('[data-focus-mode="on"]')).toBeNull()
    expect(screen.getByRole('dialog')).toBe(win)
    expect(word).toHaveValue('принимаю, но поправьте подписи')
  })
})

describe('the window\'s arrows over an edit that is not saved', () => {
  it('ask before they open another task, and keep what was typed until the operator agrees', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold Internal' }))
    fireEvent.click(within(card('tk_2f6c9d04')).getByRole('button', { name: 'tk_2f6c9d04' }))
    const win = screen.getByRole('dialog')
    const shown = () => win.querySelector('[data-window]')!.getAttribute('data-window')
    fireEvent.click(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getByRole('radio', { name: 'Task card' }))
    const title = await within(win).findByLabelText('Title')
    // With nothing typed the arrows just go, there and back.
    fireEvent.click(within(win).getByRole('button', { name: 'Next task' }))
    expect(shown()).toBe('tk_3b8e1f56')
    fireEvent.click(within(win).getByRole('button', { name: 'Previous task' }))
    expect(shown()).toBe('tk_2f6c9d04')
    fireEvent.input(await within(win).findByLabelText('Title'), { target: { value: 'Описания девяти разделов' } })
    fireEvent.click(within(win).getByRole('button', { name: 'Next task' }))
    expect(shown()).toBe('tk_2f6c9d04')
    const ask = within(win).getByRole('group', { name: 'Go without saving' })
    expect(ask.textContent).toContain('tk_2f6c9d04')
    // Staying keeps the words.
    fireEvent.click(within(ask).getAllByRole('button').at(-1)!)
    expect(within(win).queryByRole('group', { name: 'Go without saving' })).toBeNull()
    expect(within(win).getByLabelText('Title')).toHaveValue('Описания девяти разделов')
    fireEvent.click(within(win).getByRole('button', { name: 'Next task' }))
    fireEvent.click(within(within(win).getByRole('group', { name: 'Go without saving' })).getByRole('button', { name: 'Go without saving' }))
    expect(shown()).toBe('tk_3b8e1f56')
    expect(title.isConnected).toBe(false)
  })
})

describe('a search inside the task card is not an edit of the task', () => {
  it('lets the arrows go on after a look through the milestone list', async () => {
    render(<Handover webPage />)
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Unfold Internal' }))
    fireEvent.click(within(card('tk_2f6c9d04')).getByRole('button', { name: 'tk_2f6c9d04' }))
    const win = screen.getByRole('dialog')
    fireEvent.click(within(win.querySelector<HTMLElement>('.cc3-tabs')!).getByRole('radio', { name: 'Task card' }))
    fireEvent.click(await within(win).findByRole('button', { name: 'Milestone: none' }))
    const search = within(win).getByRole('searchbox', { name: 'Find a milestone' })
    fireEvent.input(search, { target: { value: 'Catalogue' } })
    expect(within(within(win).getByRole('listbox', { name: 'Milestone' })).getAllByRole('option')).toHaveLength(1)
    fireEvent.keyDown(search, { key: 'Escape' })
    expect(within(win).queryByRole('listbox')).toBeNull()
    fireEvent.click(within(win).getByRole('button', { name: 'Next task' }))
    expect(within(win).queryByRole('group', { name: 'Go without saving' })).toBeNull()
    expect(win.querySelector('[data-window]')!.getAttribute('data-window')).toBe('tk_3b8e1f56')
  })
})

describe('the reading of the contract', () => {
  it('keeps a packed card out of My desk and counts a summary as one item', () => {
    const data = snapshot()
    expect(cellItems(data, 'my', 'to_accept', 'critical').flatMap((g) => g.items).map((i) => i.type)).toEqual(['batch'])
    expect(cellCards(cellItems(data, 'my', 'to_accept', 'critical')).map((c) => c.task_id)).toEqual(['tk_0000a001', 'tk_0000a002', 'tk_0000a003'])
    expect(cellItems(data, 'coordinator', 'to_accept', 'critical').flatMap((g) => g.items)).toHaveLength(3)
    expect(cellItems(data, 'my', 'to_accept', 'critical', new Set(['tk_0000a001:sub_0000a001'])).flatMap((g) => g.items)[0]).toMatchObject({ open: [{ task_id: 'tk_0000a002' }, { task_id: 'tk_0000a003' }] })
  })

  it('cuts a task text only past 480 characters, to about 240 at a word', () => {
    expect(excerptOf('a'.repeat(TEXT_WHOLE))).toBeNull()
    const long = Array.from({ length: 120 }, (_, i) => `слово${i}`).join(' ')
    const cut = excerptOf(long)!
    expect(cut.length).toBeLessThanOrEqual(TEXT_CUT)
    expect(cut.length).toBeGreaterThan(TEXT_CUT - 12)
    expect(long.startsWith(cut + ' ')).toBe(true)
  })
})

describe('the project filter', () => {
  let back: () => void
  function Address() {
    const navigate = useNavigate()
    back = () => navigate(-1)
    return <output data-address>{useLocation().search}</output>
  }
  const open = (address: string, webPage = true) => draw(
    <QueryClientProvider client={client}><MemoryRouter initialEntries={[address]}><Handover webPage={webPage} /><Address /></MemoryRouter></QueryClientProvider>,
  )
  const address = () => document.querySelector('[data-address]')!.textContent
  const strip = () => within(screen.getByRole('radiogroup', { name: 'Project' }))

  it('reads one project from the address, and the strip moves the address, Back included', async () => {
    projects = ['demo-kitchen', 'demo-notes']
    open('/handover?project=demo-notes&x=1')
    await ready()
    expect(read).toEqual(['/api/control-center?project=demo-notes'])
    expect(card('tk_0000a004')).toBeNull()
    await waitFor(() => expect(strip().getAllByRole('radio').map((r) => r.textContent)).toEqual(['All projects', 'demo-kitchen', 'demo-notes']))
    expect(strip().getByRole('radio', { name: 'demo-notes' })).toBeChecked()
    fireEvent.click(strip().getByRole('radio', { name: 'All projects' }))
    await waitFor(() => expect(card('tk_0000a004')).toBeTruthy())
    expect(read.at(-1)).toBe('/api/control-center')
    expect(address()).toBe('?x=1')
    act(() => back())
    await waitFor(() => expect(card('tk_0000a004')).toBeNull())
    expect(address()).toBe('?project=demo-notes&x=1')
  })

  it('the project already chosen is no step for Back, and ticked cards go with the list they were ticked in', async () => {
    projects = ['demo-kitchen', 'demo-notes']
    open('/handover')
    await ready()
    fireEvent.click(screen.getByRole('radio', { name: /^Coordinator/ }))
    fireEvent.click(within(card('tk_0000a004')).getByRole('checkbox', { name: 'to a summary' }))
    expect(screen.getByRole('button', { name: /^Pack into a summary/ })).toBeTruthy()
    fireEvent.click(await strip().findByRole('radio', { name: 'demo-kitchen' }))
    expect(screen.queryByRole('button', { name: /^Pack into a summary/ })).toBeNull()
    fireEvent.click(strip().getByRole('radio', { name: 'demo-kitchen' }))
    act(() => back())
    expect(address()).toBe('')
  })

  it('keeps a project the list does not name, and a way back to all', async () => {
    open('/handover?project=demo-notes')
    await ready()
    expect(strip().getAllByRole('radio').map((r) => r.textContent)).toEqual(['All projects', 'demo-notes'])
  })

  it('in the terminal window leaves the address alone', async () => {
    projects = ['demo-kitchen', 'demo-notes']
    open('/term?project=other', false)
    await ready()
    expect(read).toEqual(['/api/control-center'])
    await waitFor(() => expect(strip().getByRole('radio', { name: 'demo-notes' })).toBeTruthy())
    fireEvent.click(strip().getByRole('radio', { name: 'demo-notes' }))
    await waitFor(() => expect(read.at(-1)).toBe('/api/control-center?project=demo-notes'))
    expect(address()).toBe('?project=other')
  })
})

it('names the parent and the agents of a task on Review, from the task\'s thread', async () => {
  const fetched = globalThis.fetch
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => (String(input).endsWith('/api/tasks/tk_0000a005/thread')
    ? Response.json({
      ...thread('tk_0000a005'), part_of: 'tk_0000a004', subtasks_summary: { total: 2, done: 1, active: 1 },
      participants: [{ agent_id: 'cc-a1b2c3d4', slot: 'editor', role: 'working', substage: 'working', branch: 'feat/notes', critic_round: 1, active: true }],
    })
    : fetched(input, init))))
  render(<Handover webPage />)
  await ready()
  fireEvent.click(within(card('tk_0000a005')).getByRole('button', { name: 'tk_0000a005' }))
  const team = await waitFor(() => { const found = document.querySelector<HTMLElement>('[data-task-team]'); expect(found).toBeTruthy(); return found! })
  expect(team).toHaveTextContent('1/2')
  expect(team.querySelector('[data-participant="cc-a1b2c3d4"]')).toHaveTextContent('⎇ feat/notes')
  fireEvent.click(within(team).getByRole('button', { name: 'tk_0000a004' }))
  await waitFor(() => expect(document.querySelector('[data-window="tk_0000a004"]')).toBeTruthy())
})
