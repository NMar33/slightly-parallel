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

it('leaves branch and path optional on New worktree so the server supplies defaults', async () => {
  const calls = show({}, ['spawn'], body => ({ items: (body.items as Values[]).map(item => ({
    key: item.key, stage: 'ready', parameters: item,
  })) }), view => <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Launch' }))
  fill('Name', 'Vega')
  fill('Role', role.id)
  fireEvent.click(dialog().getByRole('radio', { name: 'New worktree' }))
  click('Launch')
  await waitFor(() => expect(calls).toHaveLength(1))
  const [item] = calls[0]!.items as { workspace: Values }[]
  expect(item!.workspace).toEqual({ type: 'worktree' })
  expect(item!.workspace.branch).toBeUndefined()
  expect(item!.workspace.path).toBeUndefined()
})

function edit(settings: Values) {
  return show(settings, [], () => ({ version: 2 }),
    view => <SettingsEditor view={view} target="registry" close={() => {}} />)
}

it('offers a branch template that counts only once it is put in', async () => {
  const calls = edit({})
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.settings).not.toHaveProperty('branch_template')
  cleanup()
  const again = edit({})
  click('Insert · batch/{team}/{task}')
  expect(dialog().getByLabelText('Branch template')).toHaveValue('batch/{team}/{task}')
  click('Save changes')
  await waitFor(() => expect(again).toHaveLength(1))
  expect(again[0]!.settings).toMatchObject({ branch_template: 'batch/{team}/{task}' })
  expect(again[0]!.settings).not.toHaveProperty('path_template')
})

it('clears a template with an empty field', async () => {
  const calls = edit({ branch_template: '{task}', path_template: '{agent}' })
  fill('Folder template', '')
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.settings).toMatchObject({ path_template: null })
  expect(calls[0]!.settings).not.toHaveProperty('branch_template')
})
