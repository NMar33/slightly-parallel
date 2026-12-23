import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { SettingsEditor } from './SettingsEditor'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub')!
const role = fixture.objects.find(o => o.type === 'Role')!
const dialog = () => within(screen.getByRole('dialog'))
const click = (name: string) => fireEvent.click(dialog().getByRole('button', { name }))
const fill = (name: string, value: string) => fireEvent.change(dialog().getByLabelText(name), { target: { value } })

function show(settings: Values, allowed: string[], answer: (body: Values) => Values, page: (view: ReturnType<typeof projectView>) => ReactNode) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, registry: true, objects: [...fixture.objects.filter(o => o.type !== 'ProjectSettings'),
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, registry: true, create_roots: ['app/one'], base: 'main', ...settings }],
  actions: { [team.id]: { allowed, blocked: {} }, project: { allowed: ['ops_config'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.includes('/api/agentops/')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json(answer(body))
  })
  render(<QueryClientProvider client={new QueryClient()}>{page(view)}</QueryClientProvider>)
  return calls
}

function launch(settings: Values, names: Values, allowed = ['spawn', 'preview_spawn']) {
  const calls = show(settings, allowed, body => ({ preview: body.preview, items: (body.items as Values[]).map(item => ({
    key: item.key, stage: body.preview ? undefined : 'ready', expected: { version: 1, names: { branch: 'batch/astra/fix' } }, names,
    parameters: { ...item, workspace: { type: 'worktree', branch: 'batch/astra/fix', path: 'vega' } },
  })) }), view => <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Launch' }))
  fill('Name', 'Vega')
  fill('Hub', hub.id)
  fill('Role', role.id)
  fill('CLI', 'codex')
  fireEvent.click(dialog().getByRole('radio', { name: 'Wait' }))
  fireEvent.click(dialog().getByRole('radio', { name: 'New worktree' }))
  return calls
}

it('leaves the names to the server, shows them and launches exactly what was shown', async () => {
  const calls = launch({ branch_template: 'batch/{team}/{task}', path_template: '{agent}' }, {
    branch: { name: 'batch/astra/fix' },
    path: { notice: 'x', notice_code: 'name_outside_template', notice_args: { template: '{agent}' } },
  })
  expect(dialog().getByText('Branch · Empty: a name by the template batch/{team}/{task}')).toBeVisible()
  expect(dialog().getByText('Relative path · Empty: a name by the template {agent}')).toBeVisible()
  expect(dialog().getByLabelText('Branch')).not.toBeRequired()
  click('Preview')
  expect(await dialog().findByText('Branch · Name by the template · batch/astra/fix')).toBeVisible()
  expect(dialog().getByText("Relative path · The name does not follow the project's template {agent}")).toBeVisible()
  click('Launch')
  await waitFor(() => expect(calls).toHaveLength(2))
  const [item] = calls[1]!.items as { expected: Values; workspace: Values }[]
  expect(item!.expected).toEqual({ version: 1, names: { branch: 'batch/astra/fix' } })
  expect(item!.workspace.branch).toBeUndefined()
  expect(item!.workspace.path).toBeUndefined()
})

it.each([
  ['the project has no template', {}, ['spawn', 'preview_spawn']],
  ['no preview can show the name', { branch_template: '{task}', path_template: '{agent}' }, ['spawn']],
])('asks for the branch and the path when %s', async (_, settings, allowed) => {
  const calls = launch(settings, {}, allowed)
  expect(dialog().getByLabelText('Branch')).toBeRequired()
  expect(dialog().getByLabelText('Relative path')).toBeRequired()
  expect(dialog().queryByText(/a name by the template/)).toBeNull()
  expect(calls).toHaveLength(0)
})

function edit(settings: Values) {
  return show(settings, [], body => ({ preview: true, changes: [{ type: 'ProjectSettings', id: 'settings', version: 2, reason: 'configured',
    after: { project: 'app', ...body.settings as Values } }] }),
  view => <SettingsEditor view={view} target="registry" close={() => {}} />)
}

it('offers a branch template that counts only once it is put in', async () => {
  const calls = edit({})
  click('Review changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.settings).not.toHaveProperty('branch_template')
  cleanup()
  const again = edit({})
  click('Insert · batch/{team}/{task}')
  expect(dialog().getByLabelText('Branch template')).toHaveValue('batch/{team}/{task}')
  click('Review changes')
  await waitFor(() => expect(again).toHaveLength(1))
  expect(again[0]!.settings).toMatchObject({ branch_template: 'batch/{team}/{task}' })
  expect(again[0]!.settings).not.toHaveProperty('path_template')
})

it('clears a template with an empty field', async () => {
  const calls = edit({ branch_template: '{task}', path_template: '{agent}' })
  fill('Folder template', '')
  click('Review changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.settings).toMatchObject({ path_template: null })
  expect(calls[0]!.settings).not.toHaveProperty('branch_template')
})
