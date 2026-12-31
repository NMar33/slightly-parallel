import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, renderHook, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { SETTINGS_QUERY_KEY } from '../../lib/settings'
import MirrorScreen from './MirrorScreen'
import type { Mirror } from './mirror'
import { useMirrored, useWindowViews } from './projection'
import type { AquaSession } from '../aqua/app/model'
import { MODE } from './snapshot'
import { WindowViews, type WindowTab } from './windowViews'

let active: Mirror
let mounts = 0
vi.mock('../terminal/Screen', async () => {
  const { useEffect } = await import('react')
  return { Screen: ({ mirror }: { mirror: Mirror }) => {
    active = mirror
    useEffect(() => { mounts++ }, [])
    return <div data-testid="screen" />
  } }
})

const open: WindowViews[] = []
afterEach(() => { cleanup(); open.splice(0).forEach(v => v.dispose()); vi.useRealTimers(); vi.unstubAllGlobals() })

const tab: WindowTab = {
  id: 'Atlas', label: 'Atlas', agent_id: 'Nova', project: 'app', state: 'working', kind: 'start',
  command: '', program: '', backend: 'plain', created: '', task_id: '', cwd: '', last_output: 0,
}
function views(update = vi.fn()) {
  const made = new WindowViews(update)
  open.push(made)
  return made
}
function choose(on = true, seen?: WindowViews) {
  const client = new QueryClient()
  client.setQueryData(SETTINGS_QUERY_KEY, { groups: [{ settings: [{ key: MODE, value: on }] }] })
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return renderHook(() => useMirrored(seen), { wrapper }).result.current
}

/** A window of the page. `answer` is a session list from the server; without one the window reads nothing, as when hidden. */
async function page(first?: AquaSession) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, { groups: [{ settings: [{ key: MODE, value: true }] }] })
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  let row = first ?? tab
  const answer = (next: AquaSession) => act(async () => {
    row = next
    await client.fetchQuery({ queryKey: ['terminal', 'sessions'], queryFn: async () => ({ sessions: [next] }), staleTime: 0 })
  })
  if (first) await answer(first)
  const { result, unmount } = renderHook(() => {
    const seen = useWindowViews([row], true)
    return { seen, mirrored: useMirrored(seen) }
  }, { wrapper })
  await waitFor(() => expect(result.current.seen).toBeDefined())
  return { answer, close: unmount, mirrored: () => result.current.mirrored(row) }
}

it('uses a view only for a chat with a seat while team mode is on', () => {
  const mirrored = choose()
  expect(mirrored({ ...tab, active_member: false })).toBe(false)
  expect(mirrored({ ...tab, id: 'Vega', active_member: true })).toBe(true)
  expect(mirrored({ ...tab, id: 'Sol' })).toBe(true)
  expect(choose(false)({ ...tab, active_member: true })).toBe(false)
})

const plain = { ...tab, active_member: false }
const joined = { ...tab, active_member: true }

it('does not change the connection when one answer leaves the seat out', async () => {
  const shown = await page(plain)
  await shown.answer(tab)
  expect(shown.mirrored()).toBe(false)
  await shown.answer(joined)
  await shown.answer(tab)
  expect(shown.mirrored()).toBe(true)
})

it('uses a view in every window while one of them shows the chat in another project', async () => {
  const here = views(), there = views()
  const [chosenHere, chosenThere] = [choose(true, here), choose(true, there)]
  expect(chosenThere(plain)).toBe(false)
  here.open(plain, 'site')
  expect(chosenHere(plain)).toBe(true)
  await waitFor(() => expect(chosenThere(plain)).toBe(true))
  const late = views()
  await waitFor(() => expect(late.mirrored(tab.id)).toBe(true))
  here.close(here.links[0]!)
  await waitFor(() => expect(there.mirrored(tab.id)).toBe(false))
  here.open(plain, 'site')
  await waitFor(() => expect(there.mirrored(tab.id)).toBe(true))
  here.dispose()
  await waitFor(() => expect(there.mirrored(tab.id)).toBe(false))
})

it('moves a hidden window to a view when the chat joins, and keeps it there when the window that saw it closes', async () => {
  const shown = await page(plain), hidden = await page(plain)
  expect([shown.mirrored(), hidden.mirrored()]).toEqual([false, false])
  await shown.answer(joined)
  expect(shown.mirrored()).toBe(true)
  await waitFor(() => expect(hidden.mirrored()).toBe(true))
  shown.close()
  // A new window asks and is answered only after the farewell of the closed one was heard.
  const late = await page()
  await waitFor(() => expect(late.mirrored()).toBe(true))
  expect(hidden.mirrored()).toBe(true)
})

it('returns every window to the plain connection when the chat leaves its team', async () => {
  const shown = await page(joined), hidden = await page(joined)
  expect([shown.mirrored(), hidden.mirrored()]).toEqual([true, true])
  await shown.answer(plain)
  expect(shown.mirrored()).toBe(false)
  await waitFor(() => expect(hidden.mirrored()).toBe(false))
  // A window opened later learns it from the hidden one.
  shown.close()
  const late = await page()
  await waitFor(() => expect(late.mirrored()).toBe(false))
})

it('goes by the newest answer, and an unchanged one still corrects a window that knows less', async () => {
  const update = vi.fn()
  const a = views(), b = views(update)
  a.report([joined], 10)
  await waitFor(() => expect(b.seated(tab)).toBe(true))
  b.report([plain], 5)
  expect(b.seated(tab)).toBe(true)
  b.report([plain])
  await waitFor(() => expect(a.seated(tab)).toBe(false))
  a.report([joined])
  await waitFor(() => expect(b.seated(tab)).toBe(true))
  const drawn = update.mock.calls.length
  a.report([joined])
  a.open(joined, 'site')
  await waitFor(() => expect(b.mirrored(tab.id)).toBe(true))
  expect(update.mock.calls.length).toBe(drawn + 1)
})

it('gives an answer without the seat no time, so it cannot undo what another window heard', async () => {
  const a = views(), b = views()
  a.report([plain], 10)
  await waitFor(() => expect(b.seated(tab)).toBe(false))
  // The journal is busy when this window reads. The other one read the new seat a moment before.
  a.report([tab], 30)
  b.report([joined], 20)
  await waitFor(() => expect(a.seated(tab)).toBe(true))
  a.report([tab])
  const late = views()
  await waitFor(() => expect(late.seated(tab)).toBe(true))
  expect(b.seated(tab)).toBe(true)
})

it('ends with one word in both windows when they read different ones at the same moment', async () => {
  const a = views(), b = views()
  a.report([joined, { ...plain, id: 'Vega' }], 10)
  b.report([plain, { ...joined, id: 'Vega' }], 10)
  await waitFor(() => expect([a.seated({ ...tab, id: 'Vega' }), b.seated(tab)]).toEqual([true, true]))
  expect([a.seated(tab), b.seated({ ...tab, id: 'Vega' })]).toEqual([true, true])
  a.report([plain], 11)
  await waitFor(() => expect(b.seated(tab)).toBe(false))
})

const refuse = () => act(() => active.close(4410))
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))
function mirror() {
  vi.useFakeTimers()
  mounts = 0
  render(<QueryClientProvider client={new QueryClient()}><MirrorScreen agentId="Nova" token="" project="app" sid="Atlas" /></QueryClientProvider>)
}

it('tries again at once while a plain connection leaves', async () => {
  mirror()
  refuse()
  expect(screen.queryByRole('alert')).toBeNull()
  await pass(250)
  expect(screen.getByTestId('screen')).toBeVisible()
  expect(mounts).toBe(2)
})

it('says the view is unavailable, goes on trying, and recovers when the other window leaves', async () => {
  mirror()
  for (const wait of [250, 500, 1000, 2000, 4000]) { refuse(); await pass(wait) }
  refuse()
  expect(screen.getByRole('alert')).toHaveTextContent('This view is unavailable.')
  for (let i = 0; i < 3; i++) {
    await pass(8000)
    expect(screen.getByTestId('screen')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toBeVisible()
    refuse()
  }
  await pass(8000)
  expect(mounts).toBe(10)
  act(() => { active.receive(JSON.stringify({ type: 'owner', view_id: null, generation: 1, view_count: 1, cols: 80, rows: 24 })) })
  expect(screen.queryByRole('alert')).toBeNull()
  // A later refusal starts from the quick attempts again.
  refuse()
  expect(screen.queryByRole('alert')).toBeNull()
  await pass(250)
  expect(mounts).toBe(11)
})
