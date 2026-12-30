import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub' && o.name === 'Vega')!
const role = fixture.objects.find(o => o.type === 'Role')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const claude = { agent_id: 'cc-0000000a', name: 'Lyra', session_ref: 'session-lyra' }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const pick = (name: string) => fireEvent.click(screen.getByRole('radio', { name }))

function mount(item: Values = {}, answer: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, agents: [...fixture.agents, claude],
    objects: fixture.objects.map(o => o.id === failed.id ? { ...o, ...item } : o),
    actions: { [team.id]: { allowed: ['spawn'], blocked: {} }, [failed.id]: { allowed: ['retry'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((row: Values) => ({
      ...row, parameters: row, stage: 'ready', ...answer })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  return calls
}

function form() {
  click('Launch')
  fill('Name', 'Nova')
  fill('Role', role.id)
  fireEvent.click(screen.getByText('More options'))
  fill('Hub', hub.id)
}

it('forks only Claude Code and Codex chats and never sends a model of its own', async () => {
  const calls = mount()
  form()
  fill('CLI', 'codex')
  pick('Fork')
  expect(screen.queryByLabelText('CLI')).toBeNull()
  const source = screen.getByLabelText('Context source')
  expect(within(source).getAllByRole('option').map(o => o.getAttribute('value'))).toEqual(['', claude.agent_id])
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))
  expect(calls).toHaveLength(0)
  fireEvent.change(source, { target: { value: claude.agent_id } })
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  const [item] = calls[0]!.items as Values[]
  expect(item).toMatchObject({ mode: 'fork', source_agent_id: claude.agent_id })
  expect(item).not.toHaveProperty('cli')
})

it('drops the source with the mode that needed it', async () => {
  const calls = mount()
  form()
  pick('Inherit')
  fill('Context source', fixture.agents[0]!.agent_id)
  pick('Fork')
  expect(screen.getByLabelText('Context source')).toHaveValue('')
  fill('Context source', claude.agent_id)
  pick('New')
  expect(screen.queryByLabelText('Context source')).toBeNull()
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  const [item] = calls[0]!.items as Values[]
  expect(item).toMatchObject({ mode: 'new' })
  expect(item).not.toHaveProperty('source_agent_id')
})

it.each([
  ['inherited', 'Memory inherited', 'Moved'], ['empty', 'Nothing to pass on', 'Moved'], ['unknown', 'Memory transfer unconfirmed', 'Moved'],
  ['denied', 'Memory not passed on. Source memory is off', 'Memory not passed on. Source memory is off'], ['denied', 'Memory not passed on', undefined],
])('names the %s outcome once: %s', (inherit, text, reason) => {
  mount({ stage: 'ready', inherit, reason, parameters: { name: 'Sirius', mode: 'inherit', source_agent_id: claude.agent_id, context_reason: reason } })
  fireEvent.click(screen.getByText(/Agents 3/))
  expect(screen.getByText(`Context · Inherit · Lyra · ${claude.agent_id} · ${text}`)).toBeVisible()
  if (reason) expect(screen.queryAllByText(new RegExp(reason))).toHaveLength(reason === text ? 1 : 0)
})

it('does not take a running agent for a memory transfer', () => {
  mount({ stage: 'ready', inherit: null, parameters: { name: 'Sirius', mode: 'inherit', source_agent_id: claude.agent_id } })
  fireEvent.click(screen.getByText(/Agents 3/))
  expect(screen.getByText('Context · Inherit · Lyra · ' + claude.agent_id)).toBeVisible()
})

it('retries with the mode and source of the failed launch', async () => {
  const calls = mount({ parameters: { key: 's', name: 'Sirius', mode: 'fork', source_agent_id: claude.agent_id, workspace: { type: 'project' } } })
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ items: [{ mode: 'fork', source_agent_id: claude.agent_id }] })
})
