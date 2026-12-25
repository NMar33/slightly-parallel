import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(cleanup)

function show(extra: Values[] = [], cwd: string | null = null) {
  const view = projectView({ ...fixture, sessions: fixture.sessions.map(s => ({ ...s, cwd })), objects: [...fixture.objects, ...extra] })
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>)
  expect(screen.queryByRole('table')).toBeNull()
  fireEvent.click(screen.getByRole('radio', { name: 'Activity' }))
}

const [atlas, vega] = fixture.objects.filter(o => o.type === 'Hub')
const rules = { type: 'ConnectionType', id: 'review', purpose: 'Review', version: 1 }
const path = { type: 'Connection', id: 'route', type_id: rules.id, enabled: true, from_hub: atlas!.id, to_hub: vega!.id }
const item = { type: 'Request', id: 'review1', rules, from_hub: atlas!.id, to_hub: vega!.id, status: 'assigned', round: 2 }

it('groups visible participations without converting declared revisions or base commits into HEAD', () => {
  const seat = fixture.objects.find(o => o.type === 'Participation')!
  show([{ ...seat, id: 'extra', hub_id: vega!.id, workspace_id: 'extra-place' },
    { type: 'Workspace', id: 'extra-place', directory: 'app/Sol', ref: 'Sol' }], 'app/Nova')
  const table = within(screen.getByRole('table', { name: 'Who works where' }))
  expect(table.getAllByRole('row')).toHaveLength(4)
  const atlasRow = table.getByText('app/atlas').closest('tr')
  expect(atlasRow).toHaveTextContent('app/Sol')
  expect(atlasRow).not.toHaveTextContent('app/Nova')
  expect(table.getByText('CLI data')).toBeVisible()
  expect(table.getAllByText('Agent report')).toHaveLength(2)
  expect(table.getByText('refs/heads/Vega')).toBeVisible()
  expect(screen.getByText(/Server has not supplied/)).toHaveTextContent('SHA')
  expect(table.getAllByTitle('Unknown')[0]).toHaveTextContent('—')
  expect(table.queryByText(/[ab]{40}/)).toBeNull()
  expect(table.getByText('wait for go').closest('tr')).toHaveTextContent('Atlas')
})

it('labels unused and active routes and leaves a late PASS in history', () => {
  show([rules, path, { ...path, id: 'used', from_hub: vega!.id, to_hub: atlas!.id },
    { ...item, from_hub: vega!.id, to_hub: atlas!.id, connection_id: 'used' },
    { ...item, from_hub: vega!.id, to_hub: atlas!.id, connection_id: 'used', id: 'other', status: 'queued', round: null },
    { type: 'Attempt', id: 'round', request_id: item.id, round: 1, late_results: [{ outcome: 'pass' }] }])
  expect(screen.getByText('Review')).toHaveClass('border-dashed')
  const label = screen.getByText('Review · R2, In queue')
  expect(label).toHaveClass('border-solid')
  fireEvent.click(label)
  expect(screen.getByText(/Late result, not credited/)).toBeVisible()
})

it('keeps repeated one-time contacts folded until deliberately opened', () => {
  show([item, { ...item, id: 'next', status: 'completed', reason: 'pass' }])
  const label = screen.getByText('Review · One-time requests · R2')
  expect(label.closest('details')).not.toHaveAttribute('open')
  fireEvent.click(label)
  expect(label.closest('details')).toHaveAttribute('open')
  expect(screen.getAllByRole('article')).toHaveLength(2)
})

it('shows the last completed round when there is no active request', () => {
  show([{ ...item, status: 'completed', reason: 'pass' }])
  expect(screen.getByText('Review · One-time requests · R2 · PASS')).toBeVisible()
})
