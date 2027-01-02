import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { label, localTime, Place, Revision, Stamp } from './Display'
import { WorkTable } from './WorkDock'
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

it('renders consistent columns without missing-fields footer', () => {
  const data = projectView({ ...fixture, sessions: [], states: {} })
  const table = render(<WorkTable view={data} team={data.teams[0]!} />)
  expect(screen.queryByText(/Server has not supplied/)).toBeNull()
  expect(screen.getByRole('columnheader', { name: 'Status' })).toBeVisible()
  const full = projectView(fixture)
  table.rerender(<WorkTable view={full} team={full.teams[0]!} />)
  expect(screen.getByRole('columnheader', { name: 'Status' })).toBeVisible()
})

it('counts distinct visible participants with an explicit shared directory and never guesses from paths', () => {
  const view = projectView({ ...fixture, objects: fixture.objects.map(row => row.type !== 'Workspace' ? row
    : { ...row, workspace_type: row.ref ? 'worktree' : null }) })
  const team = view.teams[0]!
  const members = team.hubs.flatMap(h => h.members)
  const [atlas, vega, nova] = members
  expect(atlas.workspaceKind).toBeUndefined()
  expect(vega.workspaceKind).toBe('worktree')
  const common = { workspace: 'app', workspaceKind: 'project' as const }
  const hub = { ...team.hubs[0], members: [
    { ...atlas, ...common }, { ...atlas, ...common }, { ...vega, ...common },
    { ...nova, workspace: 'app', workspaceKind: undefined },
  ] }
  render(<WorkTable view={view} team={{ ...team, hubs: [hub] }} />)
  expect(screen.getAllByText('[shared · 2] app')).toHaveLength(2)
  expect(document.querySelector(`[data-agent="${nova.id}"]`)).not.toHaveTextContent('shared')
  expect(screen.queryByText(/worktree/)).toBeNull()
})

it('names a folder of its own in the preview and the work table', () => {
  const view = projectView({ ...fixture, objects: fixture.objects.map(row => row.type !== 'Workspace' ? row
    : { ...row, workspace_type: 'directory' }) })
  const team = view.teams[0]!
  expect(team.hubs.flatMap(h => h.members)[0].workspaceKind).toBe('directory')
  render(<><Place value={{ type: 'directory', path: 'app/Nova' }} />
    <Place value={{ type: 'existing', resource_id: 'place', access: 'reader' }} /><WorkTable view={view} team={team} /></>)
  expect(screen.getByText('After launch: Own folder · app/Nova')).toBeVisible()
  expect(screen.getByText('After launch: Ready workspace · place · Read')).toBeVisible()
  expect(screen.getAllByText(/^\[folder\]/).length).toBeGreaterThan(0)
})

it('shows one moment the same way whichever zone it was stored in', () => {
  vi.stubEnv('TZ', 'Asia/Tokyo')
  vi.useFakeTimers({ now: new Date('2026-12-23T03:05:00Z'), toFake: ['Date'] })
  try {
    for (const at of ['2026-12-23T03:00:00Z', '2026-12-23T06:00:00+03:00', '2026-12-22T22:00:00-05:00']) expect(localTime(at)).toBe('23 Dec, 12:00')
    expect(localTime('2025-12-31T15:30:00Z')).toBe('1 Jan, 00:30')
    expect(localTime('2027-01-01T03:00:00Z')).toBe('1 Jan 2027, 12:00')
    expect(localTime('Atlas')).toBe('Atlas')
    render(<Stamp at="2026-12-23T03:00:00Z" ago />)
    expect(screen.getByText('5m ago')).toHaveAttribute('title', '23 Dec, 12:00')
  } finally {
    vi.useRealTimers()
    vi.unstubAllEnvs()
  }
})
