import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { label, Place, Revision } from './Display'
import { WorkTable } from './Activity'
import { projectView } from './snapshot'
import fixture from '../../../../backend/tests/fixtures/agentops.json'

afterEach(cleanup)

it('keeps unknown codes and puts structured data behind summaries', () => {
  expect(label('Sol')).toBe('Unknown · Sol')
  render(<><Place value={{ type: 'worktree', path: 'app/Vega', branch: 'Vega', base: 'Atlas' }} />
    <Place value={{ type: 'project' }} />
    <Revision value={{ sha: 'b'.repeat(40) }} /></>)
  expect(screen.getByText('After launch: Own copy · app/Vega · Vega · Atlas')).toBeVisible()
  expect(screen.getByText('After launch: Shared project directory')).toBeVisible()
  expect(screen.getByText('Revision bbbbbbb')).toBeVisible()
  expect(screen.getByText(/"sha"/)).not.toBeVisible()
  expect(screen.getByText(/"path"/)).not.toBeVisible()
})

it('collapses missing columns and restores them on the next snapshot', () => {
  const data = projectView({ ...fixture, sessions: [], states: {} })
  const table = render(<WorkTable team={data.teams[0]!} />)
  expect(screen.getByText(/Server has not supplied/)).toHaveTextContent('CLI and model, State')
  expect(screen.queryByRole('columnheader', { name: 'State' })).toBeNull()
  table.rerender(<WorkTable team={projectView(fixture).teams[0]!} />)
  expect(screen.getByRole('columnheader', { name: 'State' })).toBeVisible()
})

it('counts distinct visible participants with an explicit shared directory and never guesses from paths', () => {
  const team = projectView({ ...fixture, objects: fixture.objects.map(row => row.type !== 'Workspace' ? row
    : { ...row, workspace_type: row.ref ? 'worktree' : null }) }).teams[0]!
  const members = team.hubs.flatMap(h => h.members)
  const [atlas, vega, nova] = members
  expect(atlas.workspaceKind).toBeUndefined()
  expect(vega.workspaceKind).toBe('worktree')
  const common = { workspace: 'app', workspaceKind: 'project' as const }
  const hub = { ...team.hubs[0], members: [
    { ...atlas, ...common }, { ...atlas, ...common }, { ...vega, ...common },
    { ...nova, workspace: 'app', workspaceKind: undefined },
  ] }
  render(<WorkTable team={{ ...team, hubs: [hub] }} />)
  expect(screen.getAllByText('Shared project directory · 2')).toHaveLength(3)
  expect(screen.getByText(nova.id).closest('tr')).not.toHaveTextContent('Shared project directory')
  expect(screen.queryByText('Own copy')).toBeNull()
})
