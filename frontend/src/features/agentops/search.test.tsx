import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import AgentOpsPage from './AgentOpsPage'
import { find } from './Search'
import { MODE, projectView } from './snapshot'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const seat = fixture.objects.find(o => o.type === 'Participation')!
const hub = fixture.objects.find(o => o.id === seat.hub_id)!
const agent = fixture.agents.find(a => a.agent_id === seat.agent_id)!
const other = { ...team, id: 'aot_other', name: 'Altair' }
const place = { type: 'Workspace', id: 'aows_x', version: 1, project: 'app', workspace_type: 'worktree', directory: 'app/one/Mira', ref: 'refs/heads/Mira', owned: [], shared: [] }
const work = { type: 'Work', id: 'aow_x', version: 1, project: 'app', goal: 'Speed up Indexing', status: 'open', task_id: 'tk_0000feed' }
const objects = [...fixture.objects.map(o => o.id === seat.id ? { ...o, workspace_id: place.id } : o), other, place, work,
  { type: 'Hub', id: 'aoh_far', version: 1, team_id: other.id, name: 'Rigel', purpose: 'work', inbound: [] },
  { type: 'Assignment', id: 'aoa_x', version: 1, work_id: work.id, participation_id: seat.id, status: 'started', start: 'go' }]
const search = (query: string) => find(projectView({ ...fixture, objects } as never), query)

it.each([
  ['an agent by part of the name', agent.name!.slice(1).toUpperCase(), 'Agent'],
  ['an agent by ID', agent.agent_id, 'ID'],
  ['work by its words', 'indexing', 'Assignment'],
  ['work by the task', 'tk_0000FEED', 'Task'],
  ['a workspace by its branch', 'heads/mira', 'Branch'],
])('finds %s and names the place', (_, query, field) => {
  const found = search(query).filter(row => row.field === field)
  expect(found.length).toBeGreaterThan(0)
  expect(found[0]).toMatchObject({ team: { id: team.id }, hub: { id: hub.id } })
})

it('finds nothing for spaces or for words that are nowhere', () => {
  expect(search('   ')).toEqual([])
  expect(search('nowhere to be found')).toEqual([])
})

it('opens the team of a result and moves to its hub', async () => {
  vi.stubGlobal('fetch', async (path: string) => Response.json(path.endsWith('ops_read') ? { ...fixture, objects }
    : path === '/api/settings' ? { groups: [{ settings: [{ key: MODE, value: true }] }] } : { projects: [{ code: 'app' }] }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  const field = await screen.findByRole('searchbox', { name: 'Search AgentOps' })
  expect(screen.getByRole('combobox', { name: 'Team' })).toHaveValue(team.id)
  fireEvent.change(field, { target: { value: 'nowhere' } })
  expect(screen.getByText('Nothing found')).toBeVisible()
  fireEvent.change(field, { target: { value: 'rigel' } })
  fireEvent.click(screen.getByRole('button', { name: /^Hub · Rigel/ }))
  expect(screen.getByRole('combobox', { name: 'Team' })).toHaveValue(other.id)
  expect(document.activeElement).toHaveAttribute('data-direction', 'aoh_far')
})
