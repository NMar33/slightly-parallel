import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import '@testing-library/jest-dom/vitest'

import { TaskAddModal } from './TaskEditor'
import { SendBack } from './SendBack'
import { askToTrack, useAsk } from '../../../lib/timer'
import type { TaskRow } from './model'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderEditor(task: TaskRow) {
  const onSaved = vi.fn()
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <TaskAddModal projectCode="p" initialStatus="todo" existingTask={task} onClose={() => {}} onSaved={onSaved} />
  </MemoryRouter></QueryClientProvider>)
  return onSaved
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); localStorage.clear() })

describe('TaskAddModal', () => {
  it('offers tracking inside the task dialog alongside its status controls', async () => {
    const task = { id: 'tk_reminder', title: 'Check the draft', status: 'todo', project: 'p' } as TaskRow
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url === '/api/time/auto') return json(200, { modes: {}, default_mode: 'remind' })
      if (url === '/api/time/running') return json(200, { running: [] })
      return json(200, {})
    }))
    askToTrack({ project: 'p', title: 'Earlier terminal' })
    const globalAsk = renderHook(useAsk)
    expect(globalAsk.result.current?.title).toBe('Earlier terminal')
    renderEditor(task)
    const dialog = within(screen.getByRole('dialog'))
    const reminder = await dialog.findByRole('status', { name: 'Track time' })
    expect(globalAsk.result.current).toBeNull()
    expect(reminder).toHaveTextContent(task.title!)
    const done = dialog.getByRole('radio', { name: 'Done' })
    fireEvent.click(done)
    expect(done).toBeChecked()
  })

  it('hangs the window of a new task from the top of the page, as the window of an existing one', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json(200, {})))
    render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
      <TaskAddModal projectCode="p" initialStatus="todo" onClose={() => {}} onSaved={() => {}} />
    </MemoryRouter></QueryClientProvider>)
    const scrim = (await screen.findByRole('dialog', { name: 'New task' })).parentElement!
    // Modal's `top`: from the top, not from the middle of the page.
    expect(scrim.className).toContain('items-start')
    expect(scrim.className).not.toContain('items-center')
  })

  it('keeps the description read-only until its initial read arrives', async () => {
    const task = { id: 'tk_loading', title: 'Original title', status: 'todo', project: 'p' } as TaskRow
    let finishRead!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { finishRead = resolve })
    vi.stubGlobal('fetch', vi.fn((url: string) => url === `/api/tasks/${task.id}` ? pending : Promise.resolve(json(200, {}))))
    renderEditor(task)
    const description = screen.getByLabelText('Description', { exact: false }) as HTMLTextAreaElement
    expect(description.readOnly).toBe(true)
    expect(description).toHaveAttribute('placeholder', 'Loading description…')
    const title = screen.getByDisplayValue(task.title!)
    fireEvent.change(title, { target: { value: 'Edited title' } })
    await act(async () => finishRead(json(200, { turns: [{ n: 1, text: 'Stored description' }] })))
    expect(description).toHaveValue('Stored description')
    expect(description.readOnly).toBe(false)
    expect(title).toHaveValue('Edited title')
  })

  it.each(['archive', 'restore', 'delete'] as const)('saves title and description before %s', async (action) => {
    const task = { id: 'tk_lifecycle', title: 'Original', status: 'todo', project: 'p',
      archived_at: action === 'restore' ? '2026-11-30T10:00:00' : '' } as TaskRow
    const posts: Array<{ url: string; body: Record<string, unknown> }> = []
    let finishSave!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { finishSave = resolve })
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push({ url, body: JSON.parse(String(init.body)) })
        if (url.endsWith('/update')) return pending
      }
      if (url === `/api/tasks/${task.id}`) return json(200, { turns: [{ n: 1, text: 'Original body' }] })
      return json(200, {})
    }))
    const saved = renderEditor(task)
    const description = await screen.findByDisplayValue('Original body')
    fireEvent.change(screen.getByDisplayValue('Original'), { target: { value: 'Updated title' } })
    fireEvent.change(description, { target: { value: 'Updated body' } })
    fireEvent.click(screen.getByRole('button', { name: action }))
    if (action === 'delete') {
      fireEvent.change(description, { target: { value: 'Body edited after asking' } })
      fireEvent.click(within(screen.getByRole('group', { name: 'Delete' })).getByRole('button', { name: 'Delete' }))
    }
    expect(posts).toEqual([{ url: `/api/tasks/${task.id}/update`, body: {
      title: 'Updated title', description: action === 'delete' ? 'Body edited after asking' : 'Updated body', actor: 'operator',
    } }])
    expect(description).toHaveAttribute('readonly')
    expect(saved).not.toHaveBeenCalled()
    await act(async () => finishSave(json(200, {})))
    await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
    expect(posts.map((p) => p.url)).toEqual([`/api/tasks/${task.id}/update`, `/api/tasks/${task.id}/${action}`])
  })

  it('keeps edits after a failed save and archives only after a successful retry', async () => {
    const task = { id: 'tk_retry', title: 'Original', status: 'todo', project: 'p' } as TaskRow
    const posts: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(url)
        if (posts.length === 1) return json(503, { detail: 'Try again' })
      }
      if (url === `/api/tasks/${task.id}`) return json(200, { turns: [{ n: 1, text: 'Original body' }] })
      return json(200, {})
    }))
    const saved = renderEditor(task)
    const description = await screen.findByDisplayValue('Original body')
    fireEvent.change(description, { target: { value: 'Keep this edit' } })
    const archive = screen.getByRole('button', { name: 'archive' })
    fireEvent.click(archive)
    expect(await screen.findByText(/Couldn't save:.*Try again/)).toBeInTheDocument()
    expect(description).toHaveValue('Keep this edit')
    expect(saved).not.toHaveBeenCalled()
    expect(posts).toEqual([`/api/tasks/${task.id}/update`])
    fireEvent.click(archive)
    await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
    expect(posts).toEqual([`/api/tasks/${task.id}/update`, `/api/tasks/${task.id}/update`, `/api/tasks/${task.id}/archive`])
  })

  it('keeps a saved new turn when archiving fails and avoids appending it again on retry', async () => {
    const task = { id: 'tk_turn_archive', title: 'Original', status: 'todo', project: 'p' } as TaskRow
    const first = { n: 1, text: 'First turn' }
    const posts: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(url)
        if (url.endsWith('/turn')) return json(201, { turns: [first, { n: 2, text: 'Next turn' }] })
        if (posts.length === 2) return json(503, { detail: 'Could not archive yet' })
      }
      if (url === `/api/tasks/${task.id}`) return json(200, { turns: [first] })
      return json(200, {})
    }))
    const saved = renderEditor(task)
    const description = await screen.findByDisplayValue('First turn')
    fireEvent.click(screen.getByRole('button', { name: '+ next turn' }))
    fireEvent.change(description, { target: { value: 'Next turn' } })
    const archive = screen.getByRole('button', { name: 'archive' })
    fireEvent.click(archive)
    await waitFor(() => expect(archive).toBeEnabled())
    expect(posts).toEqual([`/api/tasks/${task.id}/turn`, `/api/tasks/${task.id}/archive`])
    expect(description).toHaveValue('Next turn')
    expect(saved).not.toHaveBeenCalled()
    fireEvent.click(archive)
    await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
    expect(posts).toEqual([`/api/tasks/${task.id}/turn`, `/api/tasks/${task.id}/archive`, `/api/tasks/${task.id}/archive`])
  })

  it.each(['milestone', 'cores'] as const)('keeps the window open when the %s write fails before archiving', async (which) => {
    const task = { id: 'tk_links_archive', title: 'Original', status: 'todo', project: 'p' } as TaskRow
    const path = `/api/tasks/${task.id}`
    const milestone = '/api/milestones/ms_1/tasks'
    const cores = `${path}/cores`
    const failed = which === 'milestone' ? milestone : cores
    const posts: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const first = !posts.includes(url)
        posts.push(url)
        if (first && url === failed) return json(503, { detail: 'Try again' })
      }
      if (url === '/api/milestones?project=p') return json(200, { milestones: [{ id: 'ms_1', title: 'Release', tasks: [] }] })
      if (url === '/api/cores?project=p') return json(200, { cores: [{ id: 'cr_1', name: 'Core one', type: 'feature', status: 'view' }] })
      return json(200, {})
    }))
    const saved = renderEditor(task)
    const release = await screen.findByRole('radio', { name: 'Release' })
    fireEvent.click(release)
    fireEvent.change(await screen.findByRole('combobox', { name: 'Add a core' }), { target: { value: 'cr_1' } })
    fireEvent.change(screen.getByDisplayValue('Original'), { target: { value: 'Updated title' } })
    const archive = screen.getByRole('button', { name: 'archive' })
    fireEvent.click(archive)
    await waitFor(() => expect(archive).toBeEnabled())
    expect(posts).toEqual([`${path}/update`, milestone, cores])
    expect(saved).not.toHaveBeenCalled()
    expect(release).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('button', { name: 'Remove Core one' })).toBeInTheDocument()
    fireEvent.click(archive)
    await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
    expect(posts).toEqual([`${path}/update`, milestone, cores, failed, `${path}/archive`])
  })

  it('does not resend a saved milestone when the expanded project list arrives late', async () => {
    const task = { id: 'tk_archive_projects', title: 'Original', status: 'todo', project: 'p', projects: 'p' } as TaskRow
    const path = `/api/tasks/${task.id}`
    const milestone = '/api/milestones/ms_1/tasks'
    const cores = `${path}/cores`
    const release = { id: 'ms_1', title: 'Release', tasks: [] }
    const posts: string[] = []
    let finishRead!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { finishRead = resolve })
    let requestedExpandedList = false
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const first = !posts.includes(url)
        posts.push(url)
        if (url === cores && first) return json(503, { detail: 'Try again' })
        return json(200, {})
      }
      if (url === '/api/snapshot') return json(200, { projects: [{ code: 'p', name: 'P' }, { code: 'q', name: 'Q' }] })
      if (url === '/api/milestones?project=p') return json(200, { milestones: [release] })
      if (url === '/api/milestones?project=p%2Cq') { requestedExpandedList = true; return pending }
      if (url === '/api/cores?project=p') return json(200, { cores: [{ id: 'cr_1', name: 'Core one', type: 'feature', status: 'view' }] })
      return json(200, {})
    }))
    const saved = renderEditor(task)
    fireEvent.click(await screen.findByRole('radio', { name: 'Release' }))
    fireEvent.change(await screen.findByRole('combobox', { name: 'Add a core' }), { target: { value: 'cr_1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add a project' }))
    fireEvent.click(await screen.findByRole('button', { name: 'q' }))
    await waitFor(() => expect(requestedExpandedList).toBe(true))
    const archive = screen.getByRole('button', { name: 'archive' })
    fireEvent.click(archive)
    await waitFor(() => expect(archive).toBeEnabled())
    expect(posts).toEqual([`${path}/update`, milestone, cores])
    expect(saved).not.toHaveBeenCalled()
    await act(async () => finishRead(json(200, { milestones: [release, { id: 'ms_2', title: 'Other milestone', tasks: [] }] })))
    expect(await screen.findByRole('radio', { name: 'Other milestone' })).toBeInTheDocument()
    fireEvent.click(archive)
    await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
    expect(posts).toEqual([`${path}/update`, milestone, cores, cores, `${path}/archive`])
  })

  it('saves a task from supplied text and leaves the regular board draft alone', async () => {
    const boardDraft = JSON.stringify({ title: 'Other unfinished task', body: 'Keep this draft' })
    localStorage.setItem('sp-task-draft:p', boardDraft)
    const posts: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/tasks' && init?.method === 'POST') {
        posts.push(JSON.parse(String(init.body)))
        return json(200, { metadata: { id: 'tk_seed' } })
      }
      return json(200, {})
    }))
    const saved = vi.fn()
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <TaskAddModal projectCode="p" initialStatus="todo" initialTitle="Task from the draft"
            initialDescription="Markdown from the terminal" onClose={() => {}} onSaved={saved} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    expect(screen.getByDisplayValue('Task from the draft')).toBeInTheDocument()
    expect(screen.getByDisplayValue('Markdown from the terminal')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(saved).toHaveBeenCalledWith({ id: 'tk_seed' }))
    expect(posts).toMatchObject([{ title: 'Task from the draft', description: 'Markdown from the terminal' }])
    expect(localStorage.getItem('sp-task-draft:p')).toBe(boardDraft)
  })

  it('a description it could not read is not overwritten by the empty box', async () => {
    const posts: Array<{ url: string; body: Record<string, unknown> }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push({ url, body: JSON.parse(String(init.body)) })
        return json(200, {})
      }
      if (url === '/api/tasks/tk_1') return json(500, { detail: 'the task file could not be read' })
      return json(200, {})
    }))
    const task = { id: 'tk_1', title: 'Keep me', status: 'todo', project: 'p' } as TaskRow
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <TaskAddModal projectCode="p" initialStatus="todo" existingTask={task} onClose={() => {}} onSaved={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    expect(await screen.findByText('The description could not be read. Saving keeps it as it is.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts.some((p) => p.url === '/api/tasks/tk_1/update')).toBe(true))
    const update = posts.find((p) => p.url === '/api/tasks/tk_1/update')!
    expect('title' in update.body).toBe(false)              // unchanged: not sent
    expect('description' in update.body).toBe(false)
    expect('turn' in update.body).toBe(false)
  })
})

describe('what a save sends', () => {
  function open(task: TaskRow, turns: Array<{ n: number; text: string; date?: string; time?: string }>) {
    const posts: Array<{ url: string; body: Record<string, unknown> }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push({ url, body: JSON.parse(String(init.body)) })
        return json(200, {})
      }
      if (url === `/api/tasks/${task.id}`) return json(200, { metadata: task, turns, description: turns.at(-1)?.text ?? '' })
      return json(200, {})
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <TaskAddModal projectCode="p" initialStatus="todo" existingTask={task} onClose={() => {}} onSaved={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    return posts
  }

  it('only the fields that changed, and not the text when it is as it was read', async () => {
    // Before: every field went with every save. `status` among them, which the
    // server reads as the operator's verdict (the agent's report was cleared),
    // and the whole text, logged as an edit each time.
    const task = { id: 'tk_2', title: 'Fix the login', status: 'review', project: 'p', priority: 'med',
                   agent_done_by: 'cc-x', tags: 'ag_bug' } as unknown as TaskRow
    const posts = open(task, [{ n: 1, text: 'the long text' }])
    const title = await screen.findByDisplayValue('Fix the login')
    await waitFor(() => expect(screen.getByDisplayValue('the long text')).toBeInTheDocument())
    fireEvent.change(title, { target: { value: 'Fix the login page' } })
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts.some((p) => p.url === '/api/tasks/tk_2/update')).toBe(true))
    const body = posts.find((p) => p.url === '/api/tasks/tk_2/update')!.body
    expect(body).toEqual({ title: 'Fix the login page', actor: 'operator' })
  })

  it('keeps the status picker an ordinary board move', async () => {
    const task = { id: 'tk_plain_move', title: 'Review this', status: 'review', project: 'p',
      agent_done_by: 'cc-a' } as TaskRow
    const posts = open(task, [])
    fireEvent.click(screen.getByRole('radio', { name: 'Doing' }))
    expect(screen.queryByRole('dialog', { name: 'Send back' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts).toEqual([{
      url: '/api/tasks/tk_plain_move/update', body: { status: 'doing', actor: 'operator' },
    }]))
  })

  it('the text, when it changed', async () => {
    const task = { id: 'tk_3', title: 'Keep', status: 'todo', project: 'p' } as unknown as TaskRow
    const posts = open(task, [{ n: 1, text: 'one' }])
    const box = await screen.findByDisplayValue('one')
    fireEvent.change(box, { target: { value: 'one, then two' } })
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts.some((p) => p.url === '/api/tasks/tk_3/update')).toBe(true))
    const body = posts.find((p) => p.url === '/api/tasks/tk_3/update')!.body
    expect(body.description).toBe('one, then two')
    expect('status' in body).toBe(false)
  })

  it('a task with no priority shows none and keeps none', async () => {
    const task = { id: 'tk_4', title: 'Plain', status: 'todo', project: 'p', priority: '' } as unknown as TaskRow
    open(task, [])
    const group = await screen.findByRole('radiogroup', { name: 'Queue' })
    expect(within(group).getByRole('radio', { name: 'none' })).toBeChecked()
  })
})

describe('the fields of an existing task', () => {
  function openCard(task: TaskRow, answer: unknown = {}) {
    const posts: Array<{ url: string; body: Record<string, unknown> }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push({ url, body: JSON.parse(String(init.body)) })
        return json(200, answer)
      }
      return json(200, {})
    }))
    render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
      <TaskAddModal projectCode="p" initialStatus="todo" existingTask={task} onClose={() => {}} onSaved={() => {}} />
    </MemoryRouter></QueryClientProvider>)
    return posts
  }
  const statuses = () => within(screen.getByRole('radiogroup', { name: 'Status' }))

  it('leaves accepting and sending back to Review', () => {
    openCard({ id: 'tk_report', title: 'Handover', status: 'review', project: 'p', agent_done_by: 'cc-a', agent_done_at: '2026-11-29T11:00:00' } as TaskRow)
    expect(screen.queryByRole('button', { name: /Send back|Accept/ })).toBeNull()
    expect(screen.queryByText(/reported this done/)).toBeNull()
  })

  it('offers no Backlog and Next, and keeps the one an old task holds', async () => {
    openCard({ id: 'tk_new', title: 'New', status: 'todo', project: 'p' } as TaskRow)
    expect(statuses().queryByRole('radio', { name: 'Backlog' })).toBeNull()
    expect(statuses().queryByRole('radio', { name: 'Next' })).toBeNull()
    cleanup()
    const posts = openCard({ id: 'tk_old', title: 'Old', status: 'backlog', project: 'p' } as TaskRow)
    expect(statuses().getByRole('radio', { name: 'Backlog' })).toBeChecked()
    expect(statuses().queryByRole('radio', { name: 'Next' })).toBeNull()
    fireEvent.change(screen.getByDisplayValue('Old'), { target: { value: 'Old, renamed' } })
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts).toEqual([{ url: '/api/tasks/tk_old/update', body: { title: 'Old, renamed', actor: 'operator' } }]))
  })

  it('takes a misclick back to the retired status', () => {
    openCard({ id: 'tk_old', title: 'Old', status: 'next', project: 'p' } as TaskRow)
    fireEvent.click(statuses().getByRole('radio', { name: 'Doing' }))
    fireEvent.click(statuses().getByRole('radio', { name: 'Next' }))
    expect(statuses().getByRole('radio', { name: 'Next' })).toBeChecked()
  })

  it('does not undo a move made by an agent while the window is open', async () => {
    const posts: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') posts.push(JSON.parse(String(init.body)))
      return json(200, {})
    }))
    const client = new QueryClient()
    const at = (status: string) => <QueryClientProvider client={client}><MemoryRouter>
      <TaskAddModal projectCode="p" initialStatus="todo" existingTask={{ id: 'tk_live', title: 'Live', status, project: 'p' } as TaskRow} onClose={() => {}} onSaved={() => {}} />
    </MemoryRouter></QueryClientProvider>
    const shown = render(at('backlog'))
    shown.rerender(at('doing'))
    fireEvent.change(screen.getByDisplayValue('Live'), { target: { value: 'Live, renamed' } })
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts).toEqual([{ title: 'Live, renamed', actor: 'operator' }]))
  })

  it('follows an attention level that was changed elsewhere', async () => {
    let level = 'may_need'
    const row = { id: 'tk_follow', title: 'Follow', status: 'todo', project: 'p', effective_human_attention: 'may_need' }
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') { level = 'critical'; return json(200, { effective_human_attention: level }) }
      return json(200, url === '/api/tasks/tk_follow' ? { metadata: { ...row, effective_human_attention: level }, turns: [], description: '' } : {})
    }))
    const client = new QueryClient()
    render(<QueryClientProvider client={client}><MemoryRouter>
      <TaskAddModal projectCode="p" initialStatus="todo" existingTask={row as TaskRow} onClose={() => {}} onSaved={() => {}} />
    </MemoryRouter></QueryClientProvider>)
    const group = within(screen.getByRole('radiogroup', { name: 'Human attention' }))
    fireEvent.click(group.getByRole('radio', { name: 'Critical' }))
    await waitFor(() => expect(group.getByRole('radio', { name: 'Critical' })).toBeChecked())
    level = 'internal'
    await act(() => client.invalidateQueries({ queryKey: ['tasks'] }))
    await waitFor(() => expect(group.getByRole('radio', { name: 'Internal' })).toBeChecked())
  })

  it('draws no value axes and sends none of them, so what was set stays', async () => {
    const posts = openCard({ id: 'tk_axes', title: 'Axes', status: 'todo', project: 'p', impact: 'high', effort: 'S', tokens: 'low', novelty: 'fresh' } as TaskRow)
    for (const name of ['Impact', 'Effort', 'Tokens', 'Novelty']) expect(screen.queryByRole('radiogroup', { name })).toBeNull()
    fireEvent.click(within(screen.getByRole('radiogroup', { name: 'Queue' })).getByRole('radio', { name: 'P1' }))
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }))
    await waitFor(() => expect(posts).toEqual([{ url: '/api/tasks/tk_axes/update', body: { priority: 'p1', actor: 'operator' } }]))
  })

  it('sets the attention at once and shows the level the server answers with', async () => {
    const posts = openCard({ id: 'tk_att', title: 'Attention', status: 'todo', project: 'p', effective_human_attention: 'may_need' } as TaskRow, { effective_human_attention: 'critical' })
    const group = within(screen.getByRole('radiogroup', { name: 'Human attention' }))
    expect(group.getByRole('radio', { name: 'May need' })).toBeChecked()
    fireEvent.click(group.getByRole('radio', { name: 'Internal' }))
    await waitFor(() => expect(group.getByRole('radio', { name: 'Critical' })).toBeChecked())
    expect(posts).toEqual([{ url: '/api/tasks/tk_att/assess', body: { human_attention: 'internal', actor: 'operator', request_id: expect.any(String) } }])
  })

  it('names the parent, the progress of subtasks and the agents at work, and nothing without them', () => {
    openCard({ id: 'tk_alone', title: 'Alone', status: 'todo', project: 'p', part_of: '', subtasks_summary: null, participants: [] } as TaskRow)
    expect(document.querySelector('[data-task-team]')).toBeNull()
    cleanup()
    openCard({
      id: 'tk_team', title: 'Team', status: 'doing', project: 'p', part_of: 'tk_0000c001', subtasks_summary: { total: 3, done: 2, active: 1 },
      participants: [
        { agent_id: 'cc-a1b2c3d4', slot: 'backend', role: 'working', model: 'opus', effort: 'high', substage: 'verifying', branch: 'feat/menu', sha: 'abcdef1234567', critic_round: 2, active: true },
        { agent_id: 'cc-d4c3b2a1', slot: 'frontend', role: 'working', substage: 'working', active: false },
      ],
    } as TaskRow)
    const team = document.querySelector<HTMLElement>('[data-task-team]')!
    expect(within(team).getByRole('button', { name: 'tk_0000c001' })).toBeInTheDocument()
    expect(team).toHaveTextContent('2/3')
    const rows = within(within(team).getByRole('list', { name: 'Agents on the task' })).getAllByRole('listitem')
    expect(rows).toHaveLength(1)
    expect(rows[0]).toHaveTextContent('backendcc-a1b2working · verifyingopus high⎇ feat/menuabcdef123R2')
  })
})

it('returns a pending handover only after confirming a blank reason', async () => {
  const task = { id: 'tk_return', title: 'Handover', status: 'doing', project: 'p',
    agent_done_by: 'cc-a', agent_done_at: '2026-11-29T11:00:00', agent_done_note: 'Ready' } as TaskRow
  const posts: Array<{ url: string; body: Record<string, unknown> }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posts.push({ url, body: JSON.parse(String(init.body)) })
      return json(200, { task: { ...task, agent_done_by: '', agent_done_at: '', agent_done_note: '' } })
    }
    return json(200, {})
  }))
  const returned = vi.fn()
  render(<SendBack task={task} onReturned={returned} />)
  fireEvent.click(screen.getByRole('button', { name: 'Send back' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Send back' }))
  fireEvent.click(dialog.getByRole('button', { name: 'Send back' }))
  expect(posts).toEqual([])
  fireEvent.click(dialog.getByRole('button', { name: 'Send back without a reason' }))
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Send back' })).toBeNull())
  expect(posts).toEqual([{
    url: '/api/tasks/tk_return/send-back',
    body: { actor: 'operator', report: { by: 'cc-a', at: task.agent_done_at, note: 'Ready', note_id: '', version: '' },
      reason: '', comment: '', confirm_empty: true },
  }])
  expect(returned).toHaveBeenCalledOnce()
})

it('offers to resend a saved return from the task window after reopening', async () => {
  const id = 'rr_001122ff001122ff001122ff001122ff'
  const task = { id: 'tk_unsent', title: 'Returned', status: 'doing', project: 'p',
    review_outbox: JSON.stringify([{ id, to: 'cc-a', text: 'The stored reason' }]) } as TaskRow
  const posts: Array<{ url: string; body: unknown }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posts.push({ url, body: JSON.parse(String(init.body)) })
      return json(200, { task: { ...task, review_outbox: '' }, message_id: 'msg_001122ff' })
    }
    return json(200, {})
  }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <TaskAddModal projectCode="p" initialStatus="doing" existingTask={task} onClose={() => {}} onSaved={() => {}} />
  </MemoryRouter></QueryClientProvider>)
  expect(screen.getByText('Return message not sent.')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Resend' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Resend' })).toBeNull())
  expect(posts).toEqual([{ url: '/api/tasks/tk_unsent/send-back', body: { actor: 'operator', resend: id } }])
})
