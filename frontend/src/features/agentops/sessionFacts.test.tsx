import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import MirrorScreen from './MirrorScreen'
import type { Mirror } from './mirror'
import { projectQuery, terminalKey } from './snapshot'

let active: Mirror
vi.mock('../terminal/Screen', () => ({
  Screen: ({ mirror, onFocus }: { mirror: Mirror; onFocus: () => void }) => {
    active = mirror
    return <input onFocus={onFocus} onBlur={() => mirror.close(4403)} />
  },
}))

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const key = terminalKey('site', 'Atlas', 'Nova', 'terminal_id')
function mount() {
  const client = new QueryClient()
  const base = projectQuery('site').queryKey
  client.setQueryData(base, 'Vega')
  const reads: unknown[] = []
  const row = { session_id: 'Atlas', agent_id: 'Nova', cwd: '/site', working_project: 'site',
    last_write_at: new Date().toISOString(), last_write_source: 'capture', last_write_project: 'docs' }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/membership')) return Response.json({ agent_id: 'Nova', home: 'app', members: ['app', 'site'] })
    reads.push(JSON.parse(String(init.body)))
    return Response.json({ project: 'site', sessions: [row] })
  })
  render(<QueryClientProvider client={client}>
    <MirrorScreen agentId="Nova" token="" project="site" sid="Atlas" />
  </QueryClientProvider>)
  return { client, base, row, reads }
}

it('isolates the observed directory, home and captured turn and drops them on revocation', async () => {
  const { client, base, reads } = mount()
  expect(await screen.findByTitle('/site')).toHaveTextContent('Directory project: site')
  const strip = screen.getByRole('button')
  expect(strip).toHaveTextContent('Home project: app')
  expect(strip).toHaveTextContent('Last recorded turn (capture): docs')
  expect(strip).not.toHaveTextContent('/site')
  expect(client.getQueryData(base)).toBe('Vega')
  expect(key.slice(0, base.length)).toEqual(base)
  expect(client.getQueryData(key)).toMatchObject({ agent_id: 'Nova' })
  expect(reads).toEqual([{ project: 'site', terminal_id: 'Atlas' }])
  fireEvent.blur(screen.getByRole('textbox'))
  await waitFor(() => expect(client.getQueryState(key)).toBeUndefined())
  expect(screen.queryByTitle('/site')).toBeNull()
})

it('rechecks focus without deriving a project or showing a stale binding', async () => {
  const { row, reads, client } = mount()
  await screen.findByTitle('/site')
  row.cwd = ''
  row.last_write_source = ''
  fireEvent.focus(screen.getByRole('textbox'))
  await waitFor(() => expect(client.getQueryData(key)).toMatchObject({ cwd: '' }))
  expect(reads).toHaveLength(2)
  expect(screen.getByRole('button')).not.toHaveTextContent(/Directory project|Last recorded turn/)
  row.cwd = '/site'
  row.agent_id = 'Astra'
  fireEvent.focus(screen.getByRole('textbox'))
  await waitFor(() => expect(client.getQueryState(key)?.status).toBe('error'))
  expect(screen.queryByTitle('/site')).toBeNull()
})

it('keeps only the warning on the collapsed mirror and restores the collapsed strip', async () => {
  mount()
  await screen.findByTitle('/site')
  const strip = screen.getByRole('button')
  fireEvent.click(strip)
  const notice = (replacing: boolean) => act(() => {
    active.receive(JSON.stringify({ type: 'owner', view_id: null, generation: 2, view_count: 2,
      cols: 80, rows: 24, replacing }))
  })
  notice(true)
  expect(strip.textContent).toBe('A participant is being replaced. Input will go to the previous participant.')
  notice(false)
  expect(strip).toHaveTextContent('Mirror · 2')
  expect(strip).not.toHaveTextContent('Home project')
})
