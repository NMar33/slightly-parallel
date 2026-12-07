import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { toast } from 'sonner'
import { TasksKanban } from './TasksKanban'

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('keeps the confirmed task star through quick clicks, a refusal and a retry', async () => {
  let starred = false
  let finish!: (r: Response) => void
  const writes: string[] = []
  const error = vi.spyOn(toast, 'error')
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.startsWith('/api/marks') && init?.method === 'POST') {
      writes.push(url)
      const response = await new Promise<Response>((resolve) => { finish = resolve })
      if (response.ok) starred = url === '/api/marks'
      return response
    }
    if (url.startsWith('/api/settings')) return Response.json({ groups: [] })
    if (url.startsWith('/api/tasks/lanes?')) return Response.json({ lanes: [] })
    if (url.startsWith('/api/tasks?')) return Response.json({ tasks: [
      { id: 'tk_star', project: 'harbor', title: 'One task', status: 'todo', remember: starred ? 'yes' : '' },
    ] })
    return Response.json({})
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter><TasksKanban projectCode="harbor" /></MemoryRouter></QueryClientProvider>)
  const star = await screen.findByRole('button', { name: 'Mark this task as important' })
  fireEvent.click(star)
  await waitFor(() => expect(writes).toEqual(['/api/marks']))
  finish(Response.json({ detail: 'refused' }, { status: 409 }))
  await waitFor(() => expect(error).toHaveBeenCalled())
  expect(star).toHaveAttribute('aria-pressed', 'false')
  fireEvent.click(star)
  fireEvent.click(star)
  await waitFor(() => expect(writes).toHaveLength(2))
  finish(Response.json({}))
  await waitFor(() => expect(star).toHaveAttribute('aria-pressed', 'true'))
  fireEvent.click(star)
  await waitFor(() => expect(writes[2]).toBe('/api/marks/unmark'))
  finish(Response.json({}))
  await waitFor(() => expect(star).toHaveAttribute('aria-pressed', 'false'))
})
