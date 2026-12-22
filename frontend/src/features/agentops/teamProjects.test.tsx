import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const radio = (name: string, group: string) => fireEvent.click(within(screen.getByRole('radiogroup', { name: group })).getByRole('radio', { name }))

function mount(projects: string[], refusal?: Values) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === team.id ? { ...o, projects } : o),
    actions: { [team.id]: { allowed: ['ops_graph'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (!path.includes('ops_graph')) return Response.json({ projects: ['app', 'site', 'docs'].map(code => ({ code })) })
    const body = JSON.parse(String(init?.body))
    calls.push(body)
    if (refusal) return Response.json(refusal, { status: 409 })
    const { op, project } = body.changes[0]
    const after = { name: team.name, projects: op === 'add_project' ? [...projects, project] : projects.filter(p => p !== project) }
    return Response.json(body.preview ? { preview: true, changes: [{ type: 'Team', id: team.id, version: 2, reason: op, after }] } : { version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  return calls
}

it('adds the team to a project where it is not yet, after a review', async () => {
  const calls = mount(['app'])
  expect(screen.queryByText(/^Projects ·/)).toBeNull()
  click('Edit graph')
  radio('Add to project', 'Action')
  expect(screen.queryByRole('radiogroup', { name: 'Hub' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled()
  const choice = within(await screen.findByRole('radiogroup', { name: 'Project' }))
  await choice.findByRole('radio', { name: 'site' })
  expect(choice.queryByRole('radio', { name: 'app' })).toBeNull()
  expect(screen.getByText(/Members and permissions stay the same/)).toBeVisible()
  radio('site', 'Project')
  click('Review changes')
  expect(await screen.findByText('app, site')).toBeVisible()
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ team_id: team.id, expected_version: team.version, changes: [{ op: 'add_project', project: 'site' }] })
})

it('names the projects of a shared team and offers only those for removal', async () => {
  const calls = mount(['app', 'site'])
  expect(screen.getByText('Projects · app, site')).toBeVisible()
  click('Edit graph')
  radio('Remove from project', 'Action')
  const choice = within(screen.getByRole('radiogroup', { name: 'Project' }))
  expect(choice.getAllByRole('radio').map(r => r.textContent)).toEqual(['app', 'site'])
  radio('site', 'Project')
  click('Review changes')
  expect(await screen.findByRole('button', { name: 'Save changes' })).toBeEnabled()
  expect(calls[0]).toMatchObject({ preview: true, changes: [{ op: 'remove_project', project: 'site' }] })
})

it('leaves the last project to the server and shows its refusal', async () => {
  mount(['app'], { code: 'forbidden', detail: 'A team keeps at least one project', reason_code: 'team_keeps_one_project' })
  click('Edit graph')
  radio('Remove from project', 'Action')
  radio('app', 'Project')
  click('Review changes')
  expect(await screen.findByText('A team keeps at least one project')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull()
})
