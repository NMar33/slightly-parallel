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
const work = fixture.objects.find(o => o.type === 'Work')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const flip = (name: string) => fireEvent.click(screen.getByRole('switch', { name }))
const launch = () => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))

function mount(item: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === failed.id ? { ...o, ...item } : o),
    actions: { [team.id]: { allowed: ['spawn'], blocked: {} }, [failed.id]: { allowed: ['retry'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((row: Values) => ({ ...row, stage: 'ready', parameters: row })) })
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

it('sends neither an assignment nor permissions that nobody asked for', async () => {
  const calls = mount()
  form()
  launch()
  await waitFor(() => expect(calls).toHaveLength(1))
  const [item] = calls[0]!.items as Values[]
  for (const key of ['goal', 'grants', 'work', 'rights', 'overrides', 'instructions']) expect(item).not.toHaveProperty(key)
})

it('gives the first assignment and permanent permissions of this team', async () => {
  const calls = mount()
  form()
  fill('First assignment', ' Fix search ')
  expect(screen.getByLabelText('Work')).toBeDisabled()
  flip('Permissions for the new participant')
  expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' })).toBeDisabled()
  flip('Assemble team and launch agents')
  launch()
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0]!.items as Values[])[0]).toMatchObject({ goal: 'Fix search',
    grants: [{ actions: ['graph', 'spawn'], scope: { projects: ['app'], team_ids: [team.id] } }] })
})

it('takes existing work or a new assignment, never both', () => {
  mount()
  form()
  fill('Work', work.id)
  expect(screen.getByLabelText('First assignment')).toBeDisabled()
  fill('Work', '')
  expect(screen.getByLabelText('First assignment')).toBeEnabled()
})

it('retries with the assignment and permissions of the failed launch', async () => {
  const grants = [{ actions: ['graph'], scope: { projects: ['app'], team_ids: [team.id] } }]
  const calls = mount({ parameters: { key: 's', name: 'Sirius', goal: 'Fix search', grants, workspace: { type: 'project' } } })
  fireEvent.click(screen.getByText(/Agents 3/))
  expect(screen.getByText(/^Permissions for the new participant/)).toHaveTextContent('Until revoked')
  click('Retry · Sirius')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ items: [{ goal: 'Fix search', grants }] })
})

it('adds personal instructions without copying those of the role', async () => {
  const calls = mount()
  form()
  fill('Personal instructions', ' Answer briefly \n\n Ask before deploying ')
  launch()
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0]!.items as Values[])[0]!.overrides).toEqual({ added_duties: ['Answer briefly', 'Ask before deploying'] })
})
