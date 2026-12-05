import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { OverviewData } from './data'
import { NeedsYou } from './home'

const data = (review: Array<Record<string, unknown>>) =>
  ({ problems: [], review, snapshot: undefined, days: [], latestStandup: new Map() }) as unknown as OverviewData

afterEach(() => { vi.unstubAllGlobals() })

describe('NeedsYou', () => {
  it('asks again for the lens lists only, and shows a task sent back to review after it was accepted', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
    const qc = new QueryClient()
    const spy = vi.spyOn(qc, 'invalidateQueries')
    const row = { id: 'tk_1', title: 'Ship the thing', project: 'p' }
    const view = (rows: Array<Record<string, unknown>>) => (
      <QueryClientProvider client={qc}><MemoryRouter><NeedsYou data={data(rows)} /></MemoryRouter></QueryClientProvider>
    )
    const { rerender } = render(view([row]))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Accept' })) })
    expect(screen.queryByText('Ship the thing')).toBeNull()
    expect(spy.mock.calls.map((c) => c[0])).toEqual([{ queryKey: ['lens'] }])
    // The server's list drops it, then, days later, it comes back to review.
    rerender(view([]))
    rerender(view([row]))
    expect(screen.getByText('Ship the thing')).toBeInTheDocument()
  })
})

it('asks for a reason before sending a task back from Needs you', async () => {
  const fetcher = vi.fn(async (_url: string, _init?: RequestInit) => new Response(
    JSON.stringify({ task: { id: 'tk_return', status: 'doing' } }), { status: 200 },
  ))
  vi.stubGlobal('fetch', fetcher)
  const qc = new QueryClient()
  const row = { id: 'tk_return', title: 'Ready for review', project: 'p', status: 'doing', agent_done_by: 'cc-a' }
  render(<QueryClientProvider client={qc}><MemoryRouter><NeedsYou data={data([row])} /></MemoryRouter></QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Send back' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Send back' }))
  expect(fetcher).not.toHaveBeenCalled()
  fireEvent.change(dialog.getByLabelText('Reason for sending back'), { target: { value: 'Cover the empty case' } })
  fireEvent.change(dialog.getByLabelText('Comment for the agent (optional)'), { target: { value: 'Add a test' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Send back' }))
  await waitFor(() => expect(screen.queryByText('Ready for review')).toBeNull())
  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]!
  expect(url).toBe('/api/tasks/tk_return/send-back')
  expect(JSON.parse(String(init?.body))).toMatchObject({
    report: { by: 'cc-a', at: '', note: '' }, reason: 'Cover the empty case', comment: 'Add a test',
  })
})
