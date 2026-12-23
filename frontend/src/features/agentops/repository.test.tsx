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
    actions: { [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} } } } as never)
  Object.assign(view.settings, { registry: true, create_roots: ['app/one'], base: 'main' })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ preview: body.preview, items: body.items.map((row: Values) => ({ ...row, expected: {}, parameters: row })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  click('Launch')
  agents.slice(1).forEach(() => click('Add agent'))
  fill(all('Hub')[0]!, fixture.objects.find(o => o.type === 'Hub')!.id)
  fill(all('Role')[0]!, fixture.objects.find(o => o.type === 'Role')!.id)
  const radio = (name: string) => fireEvent.click(within(screen.getByRole('dialog')).getAllByRole('radio', { name })[0]!)
  radio('Wait')
  radio('New worktree')
  for (const label of ['Name', 'Branch', 'Relative path']) all(label).forEach((field, i) => fill(field, agents[i]!))
  return calls
}
const sent = async (calls: Values[]) => {
  click('Preview')
  await waitFor(() => expect(calls).toHaveLength(1))
  return (calls[0]!.items as Values[]).map(item => item.workspace as Values)
}

it('leaves the project repository to the server and lists each known one once', async () => {
  const calls = open(['Vega'])
  expect(within(all('Repository')[0]!).getAllByRole('option').map(o => o.textContent)).toEqual(
    ['Project repository', 'app', 'app/one/Atlas', 'app/one/Nova', 'Another repository'])
  expect((await sent(calls))[0]).not.toHaveProperty('repository')
})

it('requires the path of another repository and names it in the preview', async () => {
  const calls = open(['Vega'])
  fill(all('Repository')[0]!, 'other')
  click('Preview')
  expect(calls).toHaveLength(0)
  fill(screen.getByLabelText('Full path'), '/work/Sol')
  expect((await sent(calls))[0]).toMatchObject({ type: 'worktree', repository: '/work/Sol' })
  expect(await screen.findByText(/After launch: .* · \/work\/Sol · Vega/)).toBeVisible()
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
