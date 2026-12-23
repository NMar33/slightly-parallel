import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { useFreshness } from '../../lib/settings'
import AgentOpsPage from './AgentOpsPage'
import { MODE, useProjectView } from './snapshot'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it('keeps one read while the server is slow, however often the data moves', async () => {
  let stamp = 1
  const reads: AbortSignal[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    if (url === '/api/health') return Response.json({ fs_mtime: stamp, stamps: { chats: stamp, tasks: 1, scans: 1, rest: 1 } })
    if (url === '/api/settings') return Response.json({ groups: [{ settings: [{ key: MODE, value: true }] }] })
    reads.push(options.signal!)
    // The first read answers. The next one never does.
    return reads.length === 1 ? Response.json({ project: 'app', team_mode: true, agents: [], sessions: [], states: {}, objects: [], actions: {} })
      : new Promise<Response>(() => {})
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } })
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(() => { useFreshness(60_000); return useProjectView('app') }, { wrapper })
  await waitFor(() => expect(result.current.view?.project).toBe('app'))
  void client.refetchQueries({ queryKey: ['agentops', 'app'] })
  await waitFor(() => expect(reads).toHaveLength(2))
  for (stamp = 2; stamp < 5; stamp++) {
    await client.refetchQueries({ queryKey: ['freshness'] })
    await waitFor(() => expect(client.getQueryData(['freshness'])).toMatchObject({ fs_mtime: stamp }))
    await new Promise(done => setTimeout(done, 20))
  }
  expect(reads).toHaveLength(2)
  expect(reads[1]!.aborted).toBe(false)
  expect(result.current.view?.project).toBe('app')
})

/** The page on a server whose state reads answer only when the test says so. */
function slowPage() {
  let on = true
  const reads: { project: string; signal: AbortSignal; answer: () => void }[] = []
  const saved: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    const body = JSON.parse(String(options?.body ?? '{}'))
    if (url === '/api/settings') {
      if (body.values) { saved.push(body.values); on = body.values[MODE] }
      return Response.json({ groups: [{ settings: [{ key: MODE, value: on }] }] })
    }
    if (!url.startsWith('/api/agentops/')) return Response.json({ projects: [{ code: 'app' }, { code: 'site' }, { code: 'docs' }] })
    return new Promise<Response>((resolve, reject) => {
      options.signal!.addEventListener('abort', () => reject(options.signal!.reason))
      reads.push({ project: body.project, signal: options.signal!, answer: () => resolve(Response.json({ project: body.project,
        team_mode: true, agents: [], sessions: [], states: {}, actions: {},
        objects: [{ type: 'Item', id: 'i-' + body.project, name: 'Vega ' + body.project, stage: 'starting' }] })) })
    })
  }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  return { reads, saved }
}

it('says the state is loading, and turns the mode off without waiting for it', async () => {
  const { reads, saved } = slowPage()
  expect(await screen.findByText('Loading the state…')).toBeVisible()
  await waitFor(() => expect(reads).toHaveLength(1))
  fireEvent.click(screen.getByRole('switch', { name: 'Team mode' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Turn off team mode' }))
  await waitFor(() => expect(saved).toEqual([{ [MODE]: false }]))
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).not.toBeChecked())
  expect(reads.every(read => read.signal.aborted)).toBe(true)
  expect(screen.queryByText('Loading the state…')).toBeNull()
})

it('checks the projects one after another before turning the mode off, and each once', async () => {
  const { reads } = slowPage()
  await waitFor(() => expect(reads).toHaveLength(1))
  fireEvent.click(screen.getByRole('switch', { name: 'Team mode' }))
  for (const [i, project] of ['app', 'site', 'docs'].entries()) {
    await waitFor(() => expect(reads).toHaveLength(i + 1))
    await new Promise(done => setTimeout(done, 30))
    expect(reads.map(read => read.project)).toEqual(['app', 'site', 'docs'].slice(0, i + 1))
    reads[i]!.answer()
    expect(await screen.findByText(`Vega ${project} · starting`)).toBeVisible()
  }
  await waitFor(() => expect(screen.queryByText('Loading the state…')).toBeNull())
  expect(reads).toHaveLength(3)
})
