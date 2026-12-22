import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { Registry } from './Registry'
import { projectView } from './snapshot'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount(action: string, reply: Values = {}, refused = false, patch: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ version: 1, project: 'app', team_mode: false, registry: true,
    agents: [{ agent_id: 'Sol', name: 'Vega', session_ref: 'Astra' }], sessions: [], states: {},
    actions: { project: { allowed: ['register'], blocked: {} },
      Atlas: { allowed: [action], blocked: action === 'release' ? {} : { release: { reason: 'Other users remain' } } } },
    objects: [{ type: 'Resource', id: 'Atlas', version: 3, kind: 'environment', address: 'Sirius',
      status: 'active', owner: 'Sol', project: 'app', created_at: '2026-01-01T00:00:00Z', remaining_users: 4, ...patch },
    { type: 'Workspace', id: 'Nova', project: 'app', owned: [], shared: ['Atlas'] }] })
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const input = JSON.parse(String(init.body))
    calls.push({ url, ...input })
    if (refused) return Response.json({ detail: 'Occupied', owner_id: 'Sol' }, { status: 409 })
    return Response.json({ resource_id: 'Atlas', ...(input.preview ? { preview: true, cursor: 0 } : {}), ...reply })
  })
  render(<QueryClientProvider client={new QueryClient()}><Registry view={view} settings={vi.fn()} /></QueryClientProvider>)
  return calls
}

const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const change = (name: string, value: string) => fireEvent.change(screen.getByLabelText(name), { target: { value } })
async function confirm(name: string) {
  const group = await screen.findByRole('group', { name })
  fireEvent.click(within(group).getByRole('button', { name }))
  expect(await screen.findByText('Saved resource')).toBeVisible()
}

it('registers an existing permanent environment with team mode off', async () => {
  const calls = mount('use')
  expect(screen.getByRole('button', { name: 'Release resource' })).toBeDisabled()
  expect(screen.getByText('Other users remain')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Transfer responsibility' })).toBeNull()
  click('Register environment')
  change('Environment identifier', 'Astra')
  change('Agent', 'Sol')
  change('Purpose', 'Nova')
  change('Duration', '∞')
  click('Preview')
  await confirm('Register environment')
  expect(calls[1]).toMatchObject({ url: '/api/agentops/ops_resource', project: 'app', action: 'register',
    kind: 'environment', address: 'Astra', purpose: 'Nova', expires_at: null, to: 'Sol', expected_cursor: 0 })
})

it('keeps the form after a conflict and names only the returned owner', async () => {
  const calls = mount('use', {}, true)
  click('Register environment')
  change('Environment identifier', 'Sirius')
  change('Agent', 'Sol')
  change('Purpose', 'Nova')
  change('Duration', '2')
  click('Preview')
  expect(await screen.findByRole('alert')).toHaveTextContent('Occupied Vega · Sol')
  click('Back')
  expect(screen.getByLabelText('Purpose')).toHaveValue('Nova')
  expect(calls[0].expires_at).toMatch(/Z$/)
  expect(calls).toHaveLength(1)
})

it.each([['use', 'Use environment'], ['stop_use', 'Stop using']])('binds %s to the selected workspace', async (action, name) => {
  const calls = mount(action)
  click(name)
  change('Agent', 'Sol')
  fireEvent.change(screen.getAllByRole('combobox')[1], { target: { value: 'Nova' } })
  click('Preview')
  await confirm(name)
  expect(calls[1]).toMatchObject({ action, resource_id: 'Atlas', expected_version: 3, workspace_id: 'Nova', to: 'Sol' })
})

it('shows the server count before and after a partial release', async () => {
  const calls = mount('release', { status: 'review', remaining_users: 2 })
  click('Release resource')
  change('Reason', 'Nova')
  click('Preview')
  expect(await screen.findByText('Remaining users · 2')).toBeVisible()
  await confirm('Release resource')
  expect(screen.getByText('Only your use ends. The resource stays registered.')).toBeVisible()
  expect(calls[1]).toMatchObject({ action: 'release', reason: 'Nova', expected_cursor: 0, expected_version: 3 })
})

it('will not confirm a transfer with an incomplete preview', async () => {
  mount('transfer')
  click('Transfer responsibility')
  change('Agent', 'Sol')
  click('Preview')
  expect(await screen.findByRole('alert')).toHaveTextContent('Preview incomplete')
  expect(screen.queryByRole('group', { name: 'Transfer responsibility' })).toBeNull()
})

it('passes an explicit expiry with a time zone when extending a resource', async () => {
  const calls = mount('extend', { status: 'active', remaining_users: 4 })
  click('Change expiry')
  change('Duration', 'date')
  change('Date and time', '2030-02-01T14:00')
  click('Preview')
  await confirm('Change expiry')
  expect(calls[1]).toMatchObject({ action: 'extend', expires_at: new Date('2030-02-01T14:00').toISOString() })
})

it('confirms release only with the server outcome and preserves the record', async () => {
  const calls = mount('release', { status: 'released', remaining_users: 0 })
  click('Release resource')
  change('Reason', 'Nova')
  click('Preview')
  expect(await screen.findByText('No files will be deleted.')).toBeVisible()
  await confirm('Release resource')
  expect(screen.getByText('Remaining users · 0')).toBeVisible()
  expect(calls[1]).toMatchObject({ expected_cursor: 0, action: 'release' })
})

const found = [
  { kind: 'branch', address: 'refs/heads/Nova', repository: 'app/one' },
  { kind: 'worktree', address: 'app/one/Vega', repository: 'app/one' },
  { kind: 'directory', address: 'app/two/Sol', repository: null },
]

/** The Registry with scan findings. The saved one leaves the next snapshot. */
function scanned(candidates: Values[], { allowed = true, refused = false } = {}) {
  const calls: Values[] = []
  const client = new QueryClient()
  const page = (rows: Values[]) => <QueryClientProvider client={client}><Registry settings={vi.fn()} view={projectView({
    version: 1, project: 'app', team_mode: false, registry: true, objects: [], sessions: [], states: {},
    agents: [{ agent_id: 'Sol', name: 'Vega', session_ref: 'Astra' }],
    actions: { project: allowed ? { allowed: ['register'], blocked: {} } : { allowed: [], blocked: { register: { reason: 'Operator only' } } } },
    scan: { status: 'ok', at: null, errors: 0, candidates: rows as never } })} /></QueryClientProvider>
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    const input = JSON.parse(String(init.body))
    calls.push(input)
    return refused ? Response.json({ detail: 'Resource already registered' }, { status: 409 })
      : Response.json({ resource_id: 'Atlas', version: 1, ...(input.preview ? { preview: true, cursor: 7 } : {}) })
  })
  const { rerender } = render(page(candidates))
  return { calls, next: (rows: Values[]) => rerender(page(rows)) }
}

it.each(found)('registers the found $kind exactly as the scan reports it', async candidate => {
  const { calls, next } = scanned([candidate])
  click('Register')
  expect(screen.queryByLabelText('Environment identifier')).toBeNull()
  expect(screen.getByRole('dialog')).toHaveTextContent('Register · ' + candidate.address)
  expect(screen.getByRole('button', { name: 'Preview' })).toBeDisabled()
  change('Purpose', 'Search')
  expect(screen.getByRole('button', { name: 'Preview' })).toBeDisabled()
  change('Duration', '∞')
  click('Preview')
  expect(await screen.findByText('Responsible agent · Operator')).toBeVisible()
  await confirm('Register')
  const { preview, request_id, expected_cursor, ...body } = calls[1]
  expect([preview, expected_cursor]).toEqual([undefined, 7])
  expect(request_id).toBeTruthy()
  expect(body).toEqual({ project: 'app', action: 'register', kind: candidate.kind, address: candidate.address,
    ...(candidate.repository && { repository: candidate.repository }), purpose: 'Search', work_ids: [], expires_at: null })
  next([])
  expect(screen.queryByRole('table')).toBeNull()
  expect(screen.getByText('Saved resource')).toBeVisible()
})

it('names another responsible agent for a finding and shows a refusal', async () => {
  const { calls } = scanned(found, { refused: true })
  fireEvent.click(screen.getAllByRole('button', { name: 'Register' })[1])
  change('Responsible agent', 'Sol')
  change('Purpose', 'Search')
  change('Duration', '2')
  click('Preview')
  expect(await screen.findByRole('alert')).toHaveTextContent('Resource already registered')
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ to: 'Sol', address: 'app/one/Vega', preview: true })
})

it('shows findings without the button to a reader who cannot register', () => {
  scanned(found, { allowed: false })
  expect(screen.getByRole('table', { name: 'Unregistered resources' })).toHaveTextContent('app/two/Sol')
  expect(screen.queryByRole('button', { name: 'Register' })).toBeNull()
  expect(screen.getByText('Operator only')).toBeVisible()
})

it('shows the chosen expiry in local time, not in the zone it is stored in', async () => {
  vi.stubEnv('TZ', 'Asia/Tokyo')
  try {
    const calls = mount('extend', { status: 'active', remaining_users: 4 })
    click('Change expiry')
    change('Duration', 'date')
    change('Date and time', '2030-02-01T14:00')
    click('Preview')
    await confirm('Change expiry')
    expect(calls[1].expires_at).toBe('2030-02-01T05:00:00.000Z')
    cleanup()
    mount('extend', {}, false, { expires_at: calls[1].expires_at })
    const shown = document.querySelector(`time[datetime="${calls[1].expires_at}"]`)
    expect(shown).toHaveTextContent('1 Feb 2030, 14:00')
  } finally {
    vi.unstubAllEnvs()
  }
})
