import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { inspect, inspectPair, pairLabel } from '../../test/agentopsInspector'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); localStorage.clear() })

function show(extra: Values[] = [], cwd: string | null = null) {
  const view = projectView({ ...fixture, sessions: fixture.sessions.map(s => ({ ...s, cwd })), objects: [...fixture.objects, ...extra] })
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>)
}

const [atlas, vega] = fixture.objects.filter(o => o.type === 'Hub')
const rules = { type: 'ConnectionType', id: 'review', purpose: 'Review', version: 1 }
const path = { type: 'Connection', id: 'route', type_id: rules.id, enabled: true, from_hub: atlas!.id, to_hub: vega!.id }
const item = { type: 'Request', id: 'review1', rules, from_hub: atlas!.id, to_hub: vega!.id, status: 'assigned', round: 2 }

it('keeps every agent of the table to one line, whatever it holds', () => {
  const seat = fixture.objects.find(o => o.type === 'Participation')!
  show([{ ...seat, id: 'extra', hub_id: vega!.id, workspace_id: 'extra-place' },
    { type: 'Workspace', id: 'extra-place', directory: 'app/Sol', ref: 'Sol' }], 'app/Nova')
  const table = within(screen.getByRole('table', { name: 'Who works where' }))
  expect(table.getAllByRole('row')).toHaveLength(4)
  const row = document.querySelector(`[data-agent="${seat.agent_id}"]`)!
  // The second folder is counted, and named in the tooltip.
  expect(within(row as HTMLElement).getByText('atlas').parentElement).toHaveTextContent('atlas+1')
  expect(within(row as HTMLElement).getByText('atlas').parentElement!.title).toBe('app/atlas\napp/Sol')
  expect(row).not.toHaveTextContent('Nova')
  expect(table.getAllByText('Vega', { selector: 'span.truncate' })[0]).toBeVisible()
  expect(table.queryByText(/refs\/heads|[ab]{40}/)).toBeNull()
})

it('folds the table under the pulse of the team and remembers it', () => {
  show()
  const pulse = screen.getByRole('button', { name: /^Who works where/ })
  expect(pulse.textContent).toBe('Who works whereActive · 1In review · 0Waiting · 1')
  fireEvent.click(pulse)
  expect(screen.queryByRole('table')).toBeNull()
  cleanup()
  show()
  expect(screen.queryByRole('table')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /^Who works where/ }))
  expect(screen.getByRole('table')).toBeVisible()
})

it('lights up a place together with its row, and dims the others', () => {
  show([rules, path])
  const node = (id: string) => document.querySelector<HTMLElement>(`[data-direction="${id}"]`)!
  const nova = fixture.objects.find(o => o.type === 'Hub' && o.name === 'Nova')!
  const row = document.querySelector<HTMLElement>(`[data-agent="${fixture.objects.find(o => o.type === 'Participation' && o.hub_id === atlas!.id)!.agent_id}"]`)!
  fireEvent.mouseEnter(row)
  expect(node(atlas!.id)).not.toHaveClass('opacity-40')
  expect(node(vega!.id)).not.toHaveClass('opacity-40')
  expect(node(nova.id)).toHaveClass('opacity-40')
  fireEvent.mouseLeave(row)
  expect(node(nova.id)).not.toHaveClass('opacity-40')
  fireEvent.mouseEnter(node(atlas!.id))
  expect(row).toHaveClass('bg-hover')
  fireEvent.mouseEnter(node(nova.id))
  expect(pairLabel()).toHaveClass('opacity-20')
})

it('draws one label for two places, and leaves a late PASS in the history', () => {
  show([rules, { type: 'ConnectionType', id: 'consult', purpose: 'Consult', version: 1 },
    path, { ...path, id: 'used', from_hub: vega!.id, to_hub: atlas!.id, type_id: 'consult' },
    { ...item, from_hub: vega!.id, to_hub: atlas!.id, connection_id: 'used' },
    { ...item, from_hub: vega!.id, to_hub: atlas!.id, connection_id: 'used', id: 'other', status: 'queued', round: null },
    { type: 'Attempt', id: 'round', request_id: item.id, round: 1, late_results: [{ outcome: 'pass' }] }])
  expect(document.querySelectorAll('[data-route]')).toHaveLength(1)
  expect(pairLabel()).toHaveAccessibleName('Atlas ↔ Vega · Review · Consult · R2 · waiting for Atlas · +1')
  const panel = inspectPair()
  expect(panel.getByText('Atlas → Vega · Review')).toBeVisible()
  expect(panel.getByText('Vega → Atlas · Consult · R2, In queue')).toBeVisible()
  expect(panel.getAllByRole('article')).toHaveLength(2)
  expect(panel.getByText(/Late result, not credited/)).toBeVisible()
})

it('shows one-time requests without a route in the same pair', () => {
  show([item, { ...item, id: 'next', status: 'completed', reason: 'pass' }])
  expect(pairLabel()).toHaveAccessibleName('Atlas → Vega · Review · R2 · waiting for Vega')
  expect(inspectPair().getAllByRole('article')).toHaveLength(2)
})

it('calls a finished review finished', () => {
  show([{ ...item, status: 'completed', reason: 'pass' }])
  expect(pairLabel()).toHaveAccessibleName('Atlas → Vega · Review')
  expect(inspectPair().getByText('Atlas → Vega · Review · One-time requests · R2 · PASS')).toBeVisible()
})

it('keeps a route to another team under the graph, where no card can hold its end', () => {
  const team = fixture.objects.find(o => o.type === 'Team')!
  show([{ ...team, id: 'aot_far', name: 'Lyra' }, { ...vega!, id: 'aoh_far', team_id: 'aot_far', name: 'Rigel' }, rules, { ...path, to_hub: 'aoh_far' }])
  expect(document.querySelector('[data-route]')).toBeNull()
  fireEvent.click(screen.getByText('Review'))
  expect(screen.getByText('Lyra · Rigel')).toBeVisible()
})

it('shows the whole work and place of an agent in the inspector', () => {
  show()
  expect(inspect(vega!.id).getByText('refs/heads/Vega')).toBeVisible()
})

it('opens the place that the shown work belongs to, for an agent with several', () => {
  const seat = fixture.objects.find(o => o.type === 'Participation' && o.hub_id === atlas!.id)!
  show([{ ...seat, id: 'second', hub_id: vega!.id },
    { type: 'Work', id: 'far', version: 1, project: 'app', goal: 'Far goal', status: 'open' },
    { type: 'Assignment', id: 'far-job', version: 1, work_id: 'far', participation_id: 'second', status: 'started', started_at: '2040-01-01T00:00:00Z' }])
  fireEvent.click(within(screen.getByRole('table')).getByRole('button', { name: 'Far goal' }))
  expect(screen.getByRole('complementary')).toHaveAccessibleName('Details · Vega')
  fireEvent.click(document.querySelector(`[data-agent="${seat.agent_id}"]`)!)
  expect(screen.getByRole('complementary')).toHaveAccessibleName('Details · Vega')
})
