import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'

afterEach(cleanup)

const seat = fixture.objects.find(o => o.type === 'Participation')!
const agent = seat.agent_id!
const resource = (id: string, more: object) => ({ type: 'Resource', id, version: 2, project: 'app', kind: 'branch', address: 'refs/heads/' + id,
  status: 'active', purpose: null, creator: null, owner: null, created_at: '2026-01-02T00:00:00Z', expires_at: null, ...more })
const objects = [resource('own', { owner: agent, status: 'review' }), resource('shared', { kind: 'directory', address: 'app/one/Sol', owner: 'somebody' }),
  resource('gone', { owner: agent, status: 'released' }), resource('orphan', {}), { type: 'Use', id: 'u', resource_id: 'shared', agent_id: agent }]

function mount(registry: boolean) {
  const view = projectView({ ...fixture, registry, objects: [...fixture.objects.filter(o => !['Resource', 'Use'].includes(o.type)), ...objects] } as never)
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>)
  expect(screen.queryByText('Responsible for')).toBeNull()
  fireEvent.click(within(screen.getByRole('radiogroup', { name: 'Layer' })).getByRole('radio', { name: 'Resources' }))
}

it('shows what a participant answers for apart from what they use', () => {
  mount(true)
  const card = within(document.querySelector<HTMLElement>(`[data-direction="${seat.hub_id}"]`)!)
  const list = (title: string) => within(card.getByText(title).parentElement!)
  expect(list('Responsible for').getByText(/refs\/heads\/own/)).toHaveTextContent('Branch · refs/heads/ownNeeds reviewExpires · ∞')
  expect(list('Responsible for').queryByText(/shared|Sol|gone/)).toBeNull()
  expect(list('Uses').getByText(/app\/one\/Sol/)).toBeVisible()
})

it('counts the resources that nobody in the team answers for', () => {
  mount(true)
  fireEvent.click(screen.getByText('No one responsible in this team · 2'))
  expect(screen.getByText(/refs\/heads\/orphan/)).toBeVisible()
  expect(screen.queryByText(/refs\/heads\/gone/)).toBeNull()
})

it('says that the Registry is off instead of showing an empty layer', () => {
  mount(false)
  expect(screen.getByText('Registry is off')).toBeVisible()
  expect(screen.queryByText(/No one responsible/)).toBeNull()
})
