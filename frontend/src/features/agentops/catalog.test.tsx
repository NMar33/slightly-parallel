import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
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
const individual = { count: 0, enabled: false }
const subject = { agent_id: 'Atlas', session_ref: 'Sol' }
const binding = { ...subject, type: 'AgentRole', id: 'assigned', version: 5, role_id: role.id, role_version: 1,
  overrides: individual, effective: individual, sources: { count: 'agent', enabled: 'agent' } }
const grant = { ...subject, type: 'Grant', id: 'grant', issuer: 'operator', actions: ['graph'], expires_at: expiry, version: 3 }

function mount(after: Values, mode = true, template: Values = role, current: Values = binding, extra: Values = {}) {
  const commands: Values[] = []
  const reads = vi.fn(() => ({
    project: 'app', team_mode: mode, agents: [subject], sessions: [], states: {},
    objects: [settings, template, current, grant],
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
    if (body.grant && !body.preview) return Response.json({ grant_id: grant.id })
    return Response.json({ preview: body.preview, dependent_ids: body.revoke_id ? ['Nova'] : [],
      changes: [{ type: after.type, id: after.id, version: after.version, reason: 'changed', after }] })
  })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  return { commands, reads }
}

const click = async (name: string | RegExp, role = 'button') => fireEvent.click(await screen.findByRole(role, { name }))
async function access() {
  await click('Roles', 'radio')
  // Nobody named this chat, so its ID stands once.
  await click('Atlas')
}

it('opens Registry independently and does not write until confirmation', async () => {
  const { commands, reads } = mount(settings, false)
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).toBeEnabled())
  expect(reads).not.toHaveBeenCalled()
  await click('Settings', 'radio')
  expect(await screen.findByText(/No scan performed/)).toBeVisible()
  await click('Registry')
  await click('Registry', 'switch')
  await click('Review changes')
  await click('Cancel')
  expect(commands).toEqual([expect.objectContaining({ preview: true, expected_version: 4,
    settings: { registry: true, create_roots: [], scan_roots: [], base: null } })])
})

it('preserves false and zero in a new version and restores the original through preview', async () => {
  const { commands } = mount(role)
  await click('Roles', 'radio')
  await click('Edit role')
  fireEvent.change(screen.getByLabelText('Internal reviewers'), { target: { value: '0' } })
  await click('Off', 'radio')
  await click('Review changes')
  await click('Cancel')
  expect(commands[0]).toMatchObject({ preview: true, expected_version: 2, catalog: { fields: individual } })
  await click('Restore original version')
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(3))
  expect(commands[2]).toMatchObject({ catalog: { role_id: role.id, restore_version: 1 }, expected_version: 2 })
  expect(commands[2]).not.toHaveProperty('preview')
})

it('shows sources and resets only the selected field on upgrade', async () => {
  const { commands } = mount(binding)
  await access()
  await click('Individual values')
  expect(screen.getByText('Individual · 0')).toBeVisible()
  expect(screen.getByText('Individual · Off')).toBeVisible()
  fireEvent.click(screen.getAllByRole('button', { name: 'Restore default' })[0])
  expect(screen.getByLabelText('Internal reviewers')).toHaveValue(null)
  expect(screen.getByText('Preview shows defaults from the pinned version.')).toBeVisible()
  await click('Use latest version', 'switch')
  expect(screen.getByText('Keep individual values · Internal review')).toBeVisible()
  await click('Save role')
  await waitFor(() => expect(commands[0]).toMatchObject({ role_id: role.id, expected_role_version: 2, expected_version: 5, overrides: { count: null }, preview: true }))
})

it('shows expiry and dependencies before revoking the grant separately', async () => {
  const { commands } = mount(grant)
  await access()
  expect(screen.getByText(localTime(expiry))).toHaveAttribute('datetime', expiry)
  await click('Revoke')
  expect(await screen.findByText('Dependent grants · Nova')).toBeVisible()
  await click('Revoke')
  await waitFor(() => expect(commands).toHaveLength(2))
  expect(commands[1]).toMatchObject({ revoke_id: 'grant', expected_version: 3 })
  expect(commands[1]).not.toHaveProperty('role_id')
})

it('previews project defaults and shows the server-selected launch source', async () => {
  const { commands } = mount(settings)
  await click('Models and tiers', 'radio')
  await click('Project · app')
  fireEvent.change(screen.getByLabelText('Model'), { target: { value: 'Vega' } })
  await click('Review changes')
  await waitFor(() => expect(commands[0]).toMatchObject({ settings: { model_defaults: { model: 'Vega' } }, expected_version: 4 }))
  render(<ModelResult parameters={{ model_source: 'team', model: 'Nova', reasoning: false }} />)
  expect(screen.getByText(/Nova · false · Team/)).toBeVisible()
})

it('grants a scoped subset without updating the pinned role or silently delegating', async () => {
  const { commands } = mount(grant)
  await access()
  fireEvent.click(screen.getByRole('checkbox'))
  expect(screen.getByRole('switch', { name: 'Manage agents' })).toBeDisabled()
  await click('Answer CLI questions', 'switch')
  expect(screen.getByRole('button', { name: 'Confirm role and permissions' })).toBeDisabled()
  fireEvent.change(screen.getByLabelText('CLI answer classes'), { target: { value: 'Vega' } })
  fireEvent.change(screen.getByLabelText('Launch limit'), { target: { value: '0' } })
  await click('Confirm role and permissions')
  await click('Cancel')
  expect(commands[0]).toMatchObject({ grant: { scope: { projects: ['app'], answer_classes: ['Vega'], limits: { spawn: 0 } } }, preview: true })
  expect(commands[0]).not.toHaveProperty('role_id')
  expect(commands[0]).not.toHaveProperty('overrides')
  expect(commands[0]).not.toHaveProperty('grant.delegable')
})

it('distinguishes the provisional expiry from the saved grant timestamp', async () => {
  mount({ ...grant, expires_at: '2030-01-01T04:59:00Z' })
  await access()
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.change(screen.getByLabelText(/Duration/), { target: { value: 'limited' } })
  await click('Confirm role and permissions')
  expect(await screen.findByText(/Estimated expiry/)).toBeVisible()
  await click('Save changes')
  expect(await screen.findByRole('status')).toHaveTextContent(localTime(expiry))
})

it('drops the latest instructions when cancelling a template upgrade after reset', async () => {
  mount(binding, true, { ...role, fields: { duties: ['Nova'] } }, {
    ...binding, overrides: { duties: ['Sol'] }, effective: { duties: ['Sol'] }, sources: { duties: 'agent' },
  })
  await access()
  await click('Individual values')
  await click('Use latest version', 'switch')
  await click('Restore default')
  expect(screen.getByLabelText('Instructions')).toHaveValue('Nova')
  await click('Use latest version', 'switch')
  expect(screen.getByLabelText('Instructions')).toHaveValue('')
})

it('previews a zero scan interval separately from the escalation delay with team mode off', async () => {
  const change = { scan_interval_minutes: 0, escalation_minutes: 15 }
  const { commands } = mount({ ...settings, ...change }, false)
  await click('Settings', 'radio')
  await click('Registry')
  await click('Registry', 'switch')
  expect(screen.getByText(/Skip temporary files/)).toBeVisible()
  const interval = screen.getByLabelText('Scan interval (minutes)')
  const delay = screen.getByLabelText('Escalation delay (minutes)')
  expect(interval).toHaveValue(60)
  expect(delay).toHaveValue(60)
  fireEvent.change(interval, { target: { value: '0' } })
  fireEvent.change(delay, { target: { value: '15' } })
  await click('Review changes')
  expect(await screen.findByText('Escalation delay (minutes)', { selector: 'dt' })).toBeVisible()
  await click('Save changes')
  await waitFor(() => expect(commands).toHaveLength(2))
  expect(commands[0]).toMatchObject({ preview: true, settings: change })
  expect(commands[1]).toMatchObject({ expected_version: 4, settings: change })
})

it('shows the authorized Registry without a team and uses the server count and scan state', async () => {
  const resource = { type: 'Resource', id: 'Sol', version: 2, project: 'app', status: 'review', purpose: 'Vega',
    kind: 'environment', address: 'Nova', remaining_users: 3, owner: 'Atlas', created_at: expiry,
    expires_at: null, history: [{ at: expiry, owner: 'Sirius', version: 1 }] }
  const { commands, reads } = mount(settings, false, role, binding, {
    registry: true, agents: [{ ...subject, name: 'Sol' }], scan: { at: expiry, status: 'partial', errors: 2 },
    objects: [{ ...settings, registry: true, scan_active: false }, resource,
      { ...resource, id: 'Astra', address: 'site', project: 'site' },
      { type: 'Workspace', project: 'app', directory: 'app/Sol', id: 'Vega', owned: [], shared: ['Sol'] },
      { type: 'Use', id: 'Nova', resource_id: 'Sol', agent_id: 'Astra', workspace_id: 'Vega', ended_at: expiry }],
  })
  await waitFor(() => expect(screen.getByRole('switch', { name: 'Team mode' })).toBeEnabled())
  expect(screen.queryByRole('radio', { name: 'Teams' })).toBeNull()
  expect(reads).not.toHaveBeenCalled()
  await click('Registry', 'radio')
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
  const { commands } = mount(settings, false, role, binding, {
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
  await click('Registry', 'radio')
  const candidates = await screen.findByRole('table', { name: 'Unregistered resources' })
  expect(candidates).toHaveTextContent('Sirius')
  expect(candidates).toHaveTextContent('Nova')
  expect(candidates).not.toHaveTextContent('Astra')
  expect(screen.getByText('Resource missing')).toBeVisible()
  expect(commands).toHaveLength(0)
  await click('Check now')
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).toMatchObject({ project: 'app', action: 'scan' })
})
