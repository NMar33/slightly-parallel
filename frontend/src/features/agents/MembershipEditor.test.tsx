import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '@testing-library/jest-dom/vitest'

import { MembershipEditor, touchedByMembership } from './MembershipEditor'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const AGENT = 'cc-aaaa1111'
const BASE = { agent_id: AGENT, home: 'alpha', members: ['alpha', 'beta'], level: 2,
  summary: `agent ${AGENT}\nhome: alpha · member of: alpha, beta · runs from folder: alpha\ntask level: 2 (picks by context)` }

/** The server: GET membership and the snapshot; POST answers what `post` says,
 *  and an accepted answer is what the membership GET returns after it. */
function server(post: (body: Record<string, unknown>) => { status: number; body: unknown }) {
  const posted: Array<Record<string, unknown>> = []
  let current: unknown = BASE
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const json = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      posted.push(body)
      const got = post(body)
      if (got.status === 200) current = got.body
      return json(got.status, got.body)
    }
    if (String(url).includes('/membership')) return json(200, current)
    return json(200, { projects: [{ code: 'alpha' }, { code: 'beta' }, { code: 'gamma' }], agents: [] })
  })
  vi.stubGlobal('fetch', fetchMock)
  return posted
}

function wrap() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><MembershipEditor agentId={AGENT} /></QueryClientProvider>)
}

describe('the agent card: its projects', () => {
  it('shows each project as a chip, the home marked and without a leave', async () => {
    server(() => ({ status: 200, body: BASE }))
    wrap()
    const chips = await screen.findByRole('list', { name: 'Member projects' })
    const items = within(chips).getAllByRole('listitem')
    expect(items.map((i) => i.textContent)).toEqual(['alpha· home', 'betaleavemake home'])
    expect(screen.queryByRole('button', { name: 'Leave alpha' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Leave beta' })).toBeInTheDocument()
  })

  it('joins a project picked from the ones it is not in, and shows the summary it answers', async () => {
    const posted = server(() => ({ status: 200, body: { ...BASE, members: ['alpha', 'beta', 'gamma'],
      summary: BASE.summary.replace('alpha, beta', 'alpha, beta, gamma') } }))
    wrap()
    const pick = await screen.findByRole('combobox', { name: 'Join a project' })
    await waitFor(() => expect(within(pick).getAllByRole('option').map((o) => o.textContent)).toEqual(['join a project…', 'gamma']))
    fireEvent.change(pick, { target: { value: 'gamma' } })
    await waitFor(() => expect(posted).toEqual([{ op: 'join', project: 'gamma' }]))
    expect(await screen.findByRole('status')).toHaveTextContent('member of: alpha, beta, gamma')
  })

  it('shows the one-line refusal of a leave', async () => {
    const posted = server(() => ({ status: 409, body: { detail: `${AGENT} is not in beta` } }))
    wrap()
    fireEvent.click(await screen.findByRole('button', { name: 'Leave beta' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(`${AGENT} is not in beta`)
    expect(posted).toEqual([{ op: 'leave', project: 'beta' }])
  })

  it('offers «make home» on the other projects only, never on the home', async () => {
    server(() => ({ status: 200, body: BASE }))
    wrap()
    expect(await screen.findByRole('button', { name: 'Make beta home' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Make alpha home' })).toBeNull()
  })

  it('makes a project home after the operator confirms', async () => {
    const posted = server(() => ({ status: 200, body: { ...BASE, home: 'beta',
      summary: BASE.summary.replace('home: alpha', 'home: beta') } }))
    wrap()
    fireEvent.click(await screen.findByRole('button', { name: 'Make beta home' }))
    expect(posted).toEqual([])
    const ask = screen.getByRole('group', { name: 'Make home' })
    expect(ask).toHaveTextContent("Make beta this agent's home? The chat folder stays where it is.")
    fireEvent.click(within(ask).getByRole('button', { name: 'Make home' }))
    await waitFor(() => expect(posted).toEqual([{ op: 'home', project: 'beta' }]))
    expect(await screen.findByRole('status')).toHaveTextContent('home: beta')
    const items = within(screen.getByRole('list', { name: 'Member projects' })).getAllByRole('listitem')
    expect(items.map((i) => i.textContent)).toEqual(['alphaleavemake home', 'beta· home'])
    expect(screen.queryByRole('group', { name: 'Make home' })).toBeNull()
  })

  it('sends nothing when the operator cancels', async () => {
    const posted = server(() => ({ status: 200, body: BASE }))
    wrap()
    fireEvent.click(await screen.findByRole('button', { name: 'Make beta home' }))
    fireEvent.click(within(screen.getByRole('group', { name: 'Make home' })).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('group', { name: 'Make home' })).toBeNull()
    await new Promise((r) => setTimeout(r, 20))
    expect(posted).toEqual([])
  })

  it('sets the task level from its radio group', async () => {
    const posted = server(() => ({ status: 200, body: { ...BASE, level: 3 } }))
    wrap()
    const group = await screen.findByRole('radiogroup', { name: 'task level' })
    fireEvent.click(within(group).getByRole('radio', { name: /3/ }))
    await waitFor(() => expect(posted).toEqual([{ op: 'level', value: 3 }]))
  })
})

describe('what a membership change fetches again', () => {
  it('the agent and membership queries, the snapshot and the chat lists; nothing else', () => {
    expect(touchedByMembership(['agents', 'membership', AGENT])).toBe(true)
    expect(touchedByMembership(['agents', 'roster', 'beta'])).toBe(true)
    expect(touchedByMembership(['snapshot'])).toBe(true)
    expect(touchedByMembership(['aqua', 'chat-sessions', AGENT])).toBe(true)
    expect(touchedByMembership(['msgmenu', 'sessions', AGENT])).toBe(true)
    expect(touchedByMembership(['lens', 'decisions', 'detail', 'dc_1'])).toBe(false)
    expect(touchedByMembership(['usage', 'day'])).toBe(false)
  })
})
