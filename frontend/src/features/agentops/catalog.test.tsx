import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import AgentOpsPage from './AgentOpsPage'
import { ModelResult } from './ModelFields'
import { localTime } from './Display'
import { MODE } from './snapshot'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const expiry = '2030-01-01T05:00:00Z'
const settings = { type: 'ProjectSettings', id: 'settings', version: 4, project: 'app', scan_roots: [] }
const role = { type: 'Role', id: 'role', name: 'Vega', builtin: true, version: 2, fields: { count: 3, enabled: true } }
const coordinatorRole = { type: 'Role', id: 'coordinator', name: 'Coordinator', builtin: true, version: 1, fields: {} }
const individual = { count: 0, enabled: false }
const subject = { agent_id: 'Atlas', session_ref: 'Sol' }
const binding = { ...subject, type: 'AgentRole', id: 'assigned', version: 5, role_id: role.id, role_version: 1,
  overrides: { added_duties: ['Keep concise'] }, effective: { added_duties: ['Keep concise'] }, sources: { added_duties: 'agent' } }
const grant = { ...subject, type: 'Grant', id: 'grant', issuer: 'operator', actions: ['graph'], expires_at: expiry, version: 3 }

function mount(mode = true, extra: Values = {}) {
  const commands: Values[] = []
  const reads = vi.fn(() => ({
    project: 'app', team_mode: mode, agents: [subject], sessions: [], states: {},
    objects: [settings, role, coordinatorRole, binding, grant],
    actions: { project: { allowed: ['ops_config', 'catalog', 'preview_access'], blocked: {} },
      Atlas: { allowed: ['ops_access'], blocked: {} } },
    ...extra,
  }))
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/settings') return Response.json({ groups: [{ settings: [{ key: MODE, value: mode }] }] })
    if (path.endsWith('ops_read')) return Response.json(reads())
    if (options?.method !== 'POST') return Response.json({ projects: [{ code: 'app' }] })
    const body = JSON.parse(String(options.body))
    commands.push(body)
    return Response.json({ version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  return { commands, reads }
}

const click = async (name: string | RegExp, role = 'button') => fireEvent.click(await screen.findByRole(role, { name }))
async function openSettings(tab?: string) {
  await click('Settings')
  if (tab) await click(tab, 'radio')
}
async function access() {
  await openSettings('Roles & checks')
  await click('Atlas')
}

it('offers only the environments in Settings while team mode is off', async () => {
  const { commands, reads } = mount(false)
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).toBeEnabled())
  expect(screen.queryByRole('radio', { name: 'Roles & checks' })).toBeNull()
  expect(reads).not.toHaveBeenCalled()
  await openSettings()
  expect(await screen.findByText(/No scan performed/)).toBeVisible()
  await click('Registry settings')
  await click('Registry', 'switch')
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).not.toHaveProperty('preview')
  expect(commands[0]).toMatchObject({ expected_version: 4,
    settings: { registry: true, create_roots: [], scan_roots: [], base: null } })
})

it('saves role template edits and restores the original directly without preview', async () => {
  const { commands } = mount()
  await openSettings('Roles & checks')
  fireEvent.click((await screen.findAllByRole('button', { name: 'Edit role' }))[0]!)
  fireEvent.change(screen.getByLabelText('Internal reviewers'), { target: { value: '0' } })
  await click('Off', 'radio')
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).toMatchObject({ expected_version: 2, catalog: { fields: individual } })
  expect(commands[0]).not.toHaveProperty('preview')
  fireEvent.click((await screen.findAllByRole('button', { name: 'Edit role' }))[0]!)
  await click('Restore original version')
  await waitFor(() => expect(commands).toHaveLength(2))
  expect(commands[1]).toMatchObject({ catalog: { role_id: role.id, restore_version: 1 }, expected_version: 2 })
  expect(commands[1]).not.toHaveProperty('preview')
})

it('auto-enables coordinator permissions, keeps Personal instructions and 4 switches, and strips IAM clutter', async () => {
  const { commands } = mount()
  await access()
  expect(screen.queryByText('Delegable actions')).toBeNull()
  expect(screen.queryByLabelText('CLI answer classes')).toBeNull()
  expect(screen.queryByLabelText('Launch limit')).toBeNull()
  expect(screen.queryByRole('switch', { name: /Use latest version/ })).toBeNull()
  expect(screen.getByLabelText('Personal instructions')).toHaveValue('Keep concise')
  await click('Coordinator', 'radio')
  expect(screen.getByRole('switch', { name: 'Assemble team and launch agents' })).toBeChecked()
  expect(screen.getByRole('switch', { name: 'Create and transfer workspaces' })).toBeChecked()
  expect(screen.getByRole('switch', { name: 'Manage roles and permissions' })).toBeChecked()
  expect(screen.getByRole('switch', { name: 'Send urgent messages' })).toBeChecked()
  fireEvent.change(screen.getByLabelText('Personal instructions'), { target: { value: 'Lead the team' } })
  await click('Confirm role and permissions')
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Role and permissions' })).toBeNull())
  expect(commands).toHaveLength(1)
  expect(commands[0]).not.toHaveProperty('preview')
  expect(commands[0]).toMatchObject({
    to: 'Atlas', role_id: 'coordinator', expected_version: 5,
    overrides: { added_duties: ['Lead the team'] },
    grant: { actions: ['graph', 'spawn', 'create_resource', 'transfer', 'catalog', 'delegate', 'hard'], scope: { projects: ['app'] } },
  })
})

it('sends grant: null explicitly when assigning Coordinator with all 4 permission switches turned off', async () => {
  const { commands } = mount()
  await access()
  await click('Coordinator', 'radio')
  for (const name of ['Assemble team and launch agents', 'Create and transfer workspaces', 'Manage roles and permissions', 'Send urgent messages']) {
    fireEvent.click(screen.getByRole('switch', { name }))
  }
  await click('Save role')
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Role and permissions' })).toBeNull())
  expect(commands[0]).toMatchObject({ to: 'Atlas', role_id: 'coordinator', grant: null })
})

it('revokes an existing grant directly in one click', async () => {
  const { commands } = mount()
  await access()
  expect(screen.getByText(localTime(expiry))).toHaveAttribute('datetime', expiry)
  await click('Revoke')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).not.toHaveProperty('preview')
  expect(commands[0]).toMatchObject({ revoke_id: 'grant', expected_version: 3 })
  expect(commands[0]).not.toHaveProperty('role_id')
})

it('saves project model defaults directly and shows the server-selected launch source', async () => {
  const { commands } = mount()
  await openSettings('Models & context')
  await click('Project · app')
  fireEvent.change(screen.getByLabelText('Model'), { target: { value: 'Vega' } })
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).not.toHaveProperty('preview')
  expect(commands[0]).toMatchObject({ settings: { model_defaults: { model: 'Vega' } }, expected_version: 4 })
  render(<ModelResult parameters={{ model_source: 'team', model: 'Nova', reasoning: false }} />)
  expect(screen.getByText(/Nova · false · Team/)).toBeVisible()
})

it('saves a zero scan interval and escalation delay directly with team mode off', async () => {
  const change = { scan_interval_minutes: 0, escalation_minutes: 15 }
  const { commands } = mount(false)
  await openSettings()
  await click('Registry settings')
  await click('Registry', 'switch')
  expect(screen.getByText(/Skip temporary files/)).toBeVisible()
  const interval = screen.getByLabelText('Scan interval (minutes)')
  const delay = screen.getByLabelText('Escalation delay (minutes)')
  expect(interval).toHaveValue(60)
  expect(delay).toHaveValue(60)
  fireEvent.change(interval, { target: { value: '0' } })
  fireEvent.change(delay, { target: { value: '15' } })
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).not.toHaveProperty('preview')
  expect(commands[0]).toMatchObject({ expected_version: 4, settings: change })
})

it('shows the authorized Registry without a team inside the Settings modal', async () => {
  const resource = { type: 'Resource', id: 'Sol', version: 2, project: 'app', status: 'review', purpose: 'Vega',
    kind: 'environment', address: 'Nova', remaining_users: 3, owner: 'Atlas', created_at: expiry,
    expires_at: null, history: [{ at: expiry, owner: 'Sirius', version: 1 }] }
  const { commands, reads } = mount(false, {
    registry: true, agents: [{ ...subject, name: 'Sol' }], scan: { at: expiry, status: 'partial', errors: 2 },
    objects: [{ ...settings, registry: true, scan_active: false }, resource,
      { ...resource, id: 'Astra', address: 'site', project: 'site' },
      { type: 'Workspace', project: 'app', directory: 'app/Sol', id: 'Vega', owned: [], shared: ['Sol'] },
      { type: 'Use', id: 'Nova', resource_id: 'Sol', agent_id: 'Astra', workspace_id: 'Vega', ended_at: expiry }],
  })
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).toBeEnabled())
  expect(reads).not.toHaveBeenCalled()
  await openSettings()
  expect(await screen.findByText('Needs review')).toBeVisible()
  expect(screen.getByText(/Partial scan/)).toHaveTextContent('Scan errors · 2')
  expect(screen.getByText('3')).toBeVisible()
  expect(screen.getByText('∞')).toBeVisible()
  expect(screen.getByText('Sol · Atlas')).toBeVisible()
  expect(screen.queryByText('site')).toBeNull()
  fireEvent.click(screen.getByText('Nova'))
  expect(screen.getByText('Shared dependency')).toBeVisible()
  expect(screen.getByText(/Sirius/)).toBeVisible()
  expect(screen.getByText(/Used by/)).toHaveTextContent('Astra')
  expect(commands).toHaveLength(0)
})

it('checks the project only on request, separating candidates from missing resources', async () => {
  const { commands } = mount(false, {
    registry: true, actions: { project: { allowed: ['scan'], blocked: {} } },
    scan: { at: expiry, status: 'partial', errors: 1, candidates: [
      { kind: 'branch', address: 'Sirius', repository: 'Sol', released_at: expiry },
      { kind: 'directory', address: 'Nova', repository: null, released_at: null },
    ] },
    objects: [{ ...settings, registry: true, scan_active: false },
      { type: 'Resource', id: 'Vega', version: 1, project: 'app', status: 'active',
        kind: 'directory', address: 'Astra', discrepancy: 'missing', created_at: expiry }],
  })
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).toBeEnabled())
  await openSettings()
  const candidates = await screen.findByRole('table', { name: 'Unregistered resources' })
  expect(candidates).toHaveTextContent('Sirius')
  expect(candidates).toHaveTextContent('Nova')
  expect(candidates).not.toHaveTextContent('Astra')
  expect(screen.getByText('Resource missing')).toBeVisible()
  expect(commands).toHaveLength(0)
  await click('Check now')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).toMatchObject({ project: 'app', action: 'scan' })
  expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' })).toBeVisible()
})

it('gathers every setting under three tabs', async () => {
  mount(true, { objects: [settings, role, { type: 'ConnectionType', id: 'review', version: 1, purpose: 'Review' },
    { type: 'Team', id: 'team', version: 1, name: 'Orion', projects: ['app'], status: 'active' }], actions: { team: { allowed: ['ops_graph'], blocked: {} } } })
  await openSettings()
  const tabs = within(await screen.findByRole('radiogroup', { name: 'Settings' }))
  expect(tabs.getAllByRole('radio').map(tab => tab.textContent)).toEqual(['Models & context', 'Roles & checks', 'Environments (Advanced)'])
  const dialog = within(screen.getByRole('dialog'))
  for (const text of ['Default model', 'Tiers', 'Context limits']) expect(dialog.getByText(text)).toBeVisible()
  await click('Roles & checks', 'radio')
  for (const text of ['Create role', 'Connection types', 'Create connection type', 'Subscriptions · 0']) expect(dialog.getByText(text)).toBeVisible()
  await click('Environments (Advanced)', 'radio')
  for (const text of ['Registry settings', /^Creation roots/, /^Scan roots/, /^Base revision/]) expect(dialog.getByText(text)).toBeVisible()
})
