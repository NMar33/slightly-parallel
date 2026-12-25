import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { RoleEditor } from './RoleEditor'
import { SettingsEditor } from './SettingsEditor'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import { TeamGraph } from './TeamGraph'
import type { ProjectView, Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub')!
const role = fixture.objects.find(o => o.type === 'Role')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const clis = ['claude-code', 'codex']
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } })
const offered = (input: HTMLElement) => [...(input as HTMLInputElement).list!.options].map(o => o.value)

function show(page: (view: ProjectView) => ReactNode, item: Values = {}, allowed: string[] = []) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, clis, registry: true, objects: [
    ...fixture.objects.filter(o => o.type !== 'ProjectSettings').map(o => o.id === failed.id ? { ...o, ...item } : o),
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, registry: true, create_roots: ['app/one'], base: 'main' }],
  actions: { [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} }, [failed.id]: { allowed, blocked: {} },
    project: { allowed: ['ops_config', 'catalog'], blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.includes('/api/agentops/')) return Response.json({ groups: [] })
    calls.push(JSON.parse(String(init.body)))
    return Response.json({ items: [] })
  })
  render(<QueryClientProvider client={new QueryClient()}>{page(view)}</QueryClientProvider>)
  return calls
}
const actions = (view: ProjectView) => <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
const graph = (view: ProjectView) => <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />

it('offers only the CLIs the server can launch', () => {
  show(actions)
  click('Launch')
  for (const field of within(screen.getByRole('dialog')).getAllByLabelText('CLI')) expect(offered(field)).toEqual(clis)
  cleanup()
  show(view => <RoleEditor view={view} close={() => {}} />)
  expect(offered(screen.getByLabelText('CLI'))).toEqual(clis)
})

it('names the field a launch lacks, with its agent, and goes to it', () => {
  const calls = show(actions)
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getAllByLabelText('Name')[0], 'Vega')
  fill(dialog.getAllByLabelText('Name')[1], 'Nova')
  fill(dialog.getAllByLabelText('Hub')[0], hub.id)
  fill(dialog.getAllByLabelText('Role')[1], role.id)
  fill(dialog.getAllByLabelText('Hub')[2], hub.id)
  click('Preview')
  expect(dialog.getByRole('alert')).toHaveTextContent('Nova · Role · Fill in this field.')
  expect(dialog.getAllByLabelText('Role')[2]).toHaveFocus()
  fill(dialog.getAllByLabelText('Role')[2], role.id)
  expect(dialog.queryByRole('alert')).toBeNull()
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New worktree' })[2])
  fill(dialog.getByLabelText('Branch'), 'nova')
  click('Preview')
  expect(dialog.getByRole('alert')).toHaveTextContent('Nova · Relative path · Fill in this field.')
  expect(dialog.getByLabelText('Relative path')).toHaveFocus()
  expect(calls).toHaveLength(0)
})

it('shows on the card of a failed launch why it failed and what can be done', () => {
  show(graph, { failure: 'identity_unconfirmed', reason: 'No confirmed SP identity', session_id: 't0000001', version: 4 }, ['reconcile', 'open_terminal'])
  const card = screen.getByText(/Launch failed/).parentElement!
  expect(card.closest('details')).toBeNull()
  expect(card).toHaveTextContent('No confirmed SP identity')
  expect(within(card).getByRole('button', { name: 'Open terminal' })).toBeVisible()
  expect(within(card).getByRole('button', { name: 'Check launch · Sirius' })).toBeVisible()
})

it('says what to do next when the server knows it, and once', () => {
  const item = { failure: 'identity_unconfirmed', reason: 'No confirmed SP identity', reason_code: 'no_confirmed_sp_identity', session_id: 't0000001', version: 4 }
  const next = 'Open the existing terminal to check the CLI'
  const both = (view: ProjectView) => <>{actions(view)}{graph(view)}</>
  show(both, { ...item, next_step: next, next_step_code: 'open_existing_terminal_check' }, ['reconcile', 'open_terminal'])
  const card = () => screen.getAllByText(/Launch failed$/).at(-1)!.parentElement!
  expect(card()).toHaveTextContent('No confirmed SP identity · ' + next)
  fireEvent.click(screen.getByText(/Launch failed 1/))
  expect(screen.getAllByText(new RegExp(next))).toHaveLength(2)
  cleanup()
  show(both, item, ['reconcile', 'open_terminal'])
  expect(screen.queryByText(new RegExp(next))).toBeNull()
})

it('starts a launch again with another CLI when the first one was not available', async () => {
  const calls = show(graph, { failure: 'cli_unavailable', failed_step: 'preflight', reason: 'CLI unavailable', version: 3,
    parameters: { key: 's', name: 'Sirius', cli: 'claude', cli_source: 'direct', model: 'Astra', reasoning: 'high' } }, ['retry'])
  click('Retry · Sirius')
  expect(offered(screen.getByLabelText('CLI'))).toEqual(clis)
  fill(screen.getByLabelText('CLI'), '')
  expect(screen.getByRole('button', { name: 'Retry' })).toBeDisabled()
  fill(screen.getByLabelText('CLI'), 'claude-code')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ retry: failed.id, expected_version: 3, items: [{ key: 's', cli: 'claude-code' }] })
  expect((calls[0]!.items as Values[])[0]).not.toHaveProperty('model')
  expect((calls[0]!.items as Values[])[0]).not.toHaveProperty('reasoning')
})

it('keeps the CLI as it was when the launch failed for another reason', () => {
  for (const item of [{ version: 3 }, { version: 3, failure: 'cli_unavailable', failed_step: 'session' }]) {
    show(graph, item, ['retry'])
    click('Retry · Sirius')
    expect(screen.queryByLabelText('CLI')).toBeNull()
    cleanup()
  }
})

it('offers a folder template with a button and writes nothing by itself', () => {
  show(view => <SettingsEditor view={view} target="registry" close={() => {}} />)
  expect(screen.getByLabelText('Folder template')).toHaveValue('')
  click('Insert · {team}-{task}')
  expect(screen.getByLabelText('Folder template')).toHaveValue('{team}-{task}')
  expect(screen.queryByRole('button', { name: 'Insert · {team}-{task}' })).toBeNull()
})
