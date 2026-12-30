import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Registry } from './Registry'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const role = fixture.objects.find(o => o.type === 'Role' && o.name === 'Worker')!
const tree = { type: 'Resource', id: 'aors_1', version: 1, project: 'app', kind: 'worktree', address: 'app/one/Vega', repository: 'app/one/Nova',
  status: 'active', purpose: null, creator: null, owner: null, created_at: '2026-01-02T00:00:00Z' }
const scan = { status: 'ok', at: null, errors: 0, candidates: [
  { kind: 'branch', address: 'refs/heads/Sol', repository: 'app/one/Atlas' }, { kind: 'directory', address: 'app/one/Sirius', repository: null },
  { kind: 'branch', address: 'refs/heads/Nova', repository: 'app/one/Nova' }] }
const fill = (field: HTMLElement, value: string) => fireEvent.change(field, { target: { value } })
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const all = (label: string) => within(screen.getByRole('dialog')).getAllByLabelText(label)

function open(agents: string[]) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, registry: true, scan, objects: [...fixture.objects, tree],
    actions: { [team.id]: { allowed: ['spawn'], blocked: {} } } } as never)
  Object.assign(view.settings, { registry: true, create_roots: ['app/one'], base: 'main' })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((row: Values) => ({ ...row, stage: 'ready', parameters: row })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  click('Launch')
  agents.slice(1).forEach(() => click('Add agent'))
  const dialog = within(screen.getByRole('dialog'))
  dialog.getAllByText('More options').forEach(el => fireEvent.click(el))
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New worktree' })[0]!)
  fill(all('Role')[0]!, role.id)
  for (const label of ['Name', 'Branch', 'Relative path']) all(label).forEach((field, i) => fill(field, agents[i]!))
  return calls
}
const sent = async (calls: Values[]) => {
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  return (calls[0]!.items as Values[]).map(item => item.workspace as Values)
}

it('leaves the project repository to the server and lists each known one once', async () => {
  const calls = open(['Vega'])
  expect(within(all('Repository')[0]!).getAllByRole('option').map(o => o.textContent)).toEqual(
    ['Project repository', 'app', 'app/one/Atlas', 'app/one/Nova', 'Another repository'])
  expect((await sent(calls))[0]).not.toHaveProperty('repository')
})

it('requires the path of another repository and sends it directly', async () => {
  const calls = open(['Vega'])
  fill(all('Repository')[0]!, 'other')
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))
  expect(calls).toHaveLength(0)
  fill(screen.getByLabelText('Full path'), '/work/Sol')
  expect((await sent(calls))[0]).toMatchObject({ type: 'worktree', repository: '/work/Sol' })
})

it('lets one agent return to the project repository from the launch defaults', async () => {
  const calls = open(['Vega', 'Sol'])
  fill(all('Repository')[0]!, 'app/one/Nova')
  all('Repository').forEach(field => expect(field).toHaveValue('app/one/Nova'))
  fill(all('Repository')[2]!, '')
  const [first, second] = await sent(calls)
  expect(first).toMatchObject({ repository: 'app/one/Nova' })
  expect(second).not.toHaveProperty('repository')
})

it.each([
  [{ ref: 'refs/heads/Vega', base_sha: 'abcdef1' + '0'.repeat(33) }, 'Base revision abcdef1'],
  [{ ref: 'refs/heads/Vega', base_sha: null }, 'Base unknown'],
])('names the branch and the base of a worktree in the Registry', (facts, text) => {
  const view = projectView({ ...fixture, registry: true, objects: [{ ...tree, ...facts }] } as never)
  render(<QueryClientProvider client={new QueryClient()}><Registry view={view} settings={() => {}} /></QueryClientProvider>)
  fireEvent.click(screen.getByText('app/one/Vega'))
  expect(screen.getByText('Branch · refs/heads/Vega')).toBeVisible()
  expect(screen.getByText(text)).toBeVisible()
})
