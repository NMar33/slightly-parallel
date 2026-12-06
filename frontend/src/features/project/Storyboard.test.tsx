import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { toast } from 'sonner'
import { Storyboard } from './Storyboard'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.removeItem('sp-storyboard-open:board')
})

it('keeps the edited block until a save succeeds, including a refused first attempt', async () => {
  const doc = { id: 'doc1', title: 'Draft', kind: 'article', status: 'open' }
  let saved = 'Original block'
  const writes: string[] = []
  const deletes: string[] = []
  let finish!: (response: Response) => void
  const error = vi.spyOn(toast, 'error')
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/items/block1/delete')) deletes.push(url)
    if (url.endsWith('/items/block1/update')) {
      const text = JSON.parse(String(init?.body)).text
      writes.push(text)
      const response = await new Promise<Response>((resolve) => { finish = resolve })
      if (response.ok) saved = text
      return response
    }
    if (url.includes('/api/docs?')) return Response.json({ docs: [doc] })
    if (url.endsWith('/api/docs/doc1')) return Response.json({ doc, items: [{ id: 'block1', text: saved }] })
    return Response.json({})
  })
  localStorage.setItem('sp-storyboard-open:board', '1')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter><Storyboard projects={['p']} boardKey="board" /></MemoryRouter></QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button', { name: 'edit' }))
  const editor = screen.getByDisplayValue('Original block')
  fireEvent.change(editor, { target: { value: 'Keep this draft' } })
  fireEvent.click(screen.getByRole('button', { name: 'save' }))
  expect(screen.getByDisplayValue('Keep this draft')).toBeInTheDocument()
  await waitFor(() => expect(writes).toEqual(['Keep this draft']))
  const remove = screen.getByRole('button', { name: 'Remove block' })
  fireEvent.click(remove)
  expect(deletes).toEqual([])
  expect(remove).toBeDisabled()
  finish(Response.json({ detail: 'Save refused' }, { status: 409 }))
  await waitFor(() => expect(error).toHaveBeenCalled())
  expect(screen.getByDisplayValue('Keep this draft')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'save' }))
  await waitFor(() => expect(writes).toEqual(['Keep this draft', 'Keep this draft']))
  finish(Response.json({}))
  expect(await screen.findByText('Keep this draft', { selector: 'p' })).toBeInTheDocument()
  expect(screen.queryByDisplayValue('Keep this draft')).toBeNull()
})
