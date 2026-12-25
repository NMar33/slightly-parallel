import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { useState, type ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Access } from './Access'
import { Affected } from './GraphReview'
import type { LaunchDraft } from './LaunchForm'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import { TeamGraph } from './TeamGraph'
import type { ProjectView, Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub')!
const role = fixture.objects.find(o => o.type === 'Role' && o.name === 'Worker')!
const seats = fixture.objects.filter(o => o.type === 'Participation')
const holder = fixture.agents.find(a => a.agent_id === seats[0]!.agent_id)!
const grant = { type: 'Grant', id: 'aog_1', version: 1, agent_id: holder.agent_id, session_ref: holder.session_ref, issuer: 'operator',
  actions: ['graph'], scope: { projects: ['app'], team_ids: [team.id], role_ids: null, limits: {}, answer_classes: [] } }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

function show(page: (view: ProjectView) => ReactNode, extra: object[] = []) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: [...fixture.objects.filter(o => o.type !== 'Grant'), ...extra], actions: {
    [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} }, [holder.agent_id]: { allowed: ['ops_access'], blocked: {} },
    project: { allowed: ['preview_access'], blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.includes('/api/agentops/')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ preview: body.preview, items: (body.items ?? []).map((item: Values) => ({ ...item, stage: body.preview ? undefined : 'ready',
      expected: { version: 1 }, parameters: item })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>{page(view)}</QueryClientProvider>)
  return calls
}

it('says in words what a grant covers and who gave it, and that others have none', () => {
  show(view => <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />, [grant])
  fireEvent.click(screen.getByRole('radio', { name: 'Permissions' }))
  expect(screen.getByText('Granted by · operator')).toBeVisible()
  expect(screen.getByText(`Projects · app / Teams · ${team.name} · ${team.id}`)).toBeVisible()
  expect(screen.queryByText(/[{}]|null/)).toBeNull()
  expect(screen.getAllByText('Permissions · —').length).toBe(new Set(seats.map(s => s.id)).size - 1)
})

it('does not call the first step of a role «save»', async () => {
  const calls = show(view => <Access agent={view.agents.find(a => a.id === holder.agent_id)!} view={view} close={() => {}} />)
  expect(screen.queryByRole('button', { name: 'Save role' })).toBeNull()
  fireEvent.click(within(screen.getByRole('radiogroup', { name: 'Role' })).getByRole('radio', { name: role.name }))
  click('Review changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ preview: true, to: holder.agent_id, role_id: role.id })
})

/** The page as far as a launch goes: another section takes the actions of the team away. */
function Page({ view }: { view: ProjectView }) {
  const [section, open] = useState('Teams')
  const [left, keep] = useState<LaunchDraft>()
  return <>
    {['Teams', 'Settings'].map(name => <button key={name} onClick={() => open(name)}>{name}</button>)}
    {section === 'Teams' && <TeamActions view={view} team={view.teams[0]!} pick={() => {}} left={left} keep={keep} />}
  </>
}

it('keeps what was typed when the launch window is closed, until it is launched', async () => {
  const calls = show(view => <Page view={view} />)
  const dialog = () => within(screen.getByRole('dialog'))
  const fill = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } })
  click('Launch')
  click('Add agent')
  fill(dialog().getAllByLabelText('Name')[1], 'Nova')
  fireEvent.click(dialog().getByRole('button', { name: 'Close' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  click('Settings')
  click('Teams')
  click('Launch')
  expect(dialog().getAllByLabelText('Name').map(field => (field as HTMLInputElement).value)).toEqual(['', 'Nova'])
  click('Add agent')
  expect(dialog().getAllByLabelText('Name')).toHaveLength(3)
  fireEvent.click(dialog().getAllByRole('button', { name: 'Remove' })[2])
  fireEvent.click(dialog().getAllByRole('button', { name: 'Remove' })[0])
  fill(dialog().getByLabelText('Hub'), hub.id)
  fill(dialog().getByLabelText('Role'), role.id)
  fireEvent.click(dialog().getByRole('radio', { name: 'Wait' }))
  click('Preview')
  const launch = await waitFor(() => dialog().getByRole('button', { name: 'Launch' }))
  fireEvent.click(launch)
  await waitFor(() => expect(calls).toHaveLength(2))
  await waitFor(() => expect(dialog().getAllByRole('button')).toHaveLength(1))
  click('Close')
  click('Launch')
  expect(dialog().getByLabelText('Name')).toHaveValue('')
})

it('names open work and the imported role in words', () => {
  const work = fixture.objects.find(o => o.type === 'Work') ?? { type: 'Work', id: 'aow_1', goal: 'Count the sum', version: 1 }
  const view = projectView({ ...fixture, objects: [...fixture.objects.filter(o => o.type !== 'Work' && o.type !== 'Request'), work,
    { type: 'Request', id: 'aoq_1', work_id: work.id, status: 'assigned' }] } as never)
  expect(view.pending).toContainEqual({ id: 'aoq_1', name: work.goal, status: 'assigned' })
  render(<Affected view={view} changes={[{ type: 'AgentRole', id: 'r', version: 1, reason: 'imported', after: {} }] as never} />)
  expect(screen.getByRole('listitem')).toHaveTextContent('role assigned')
})
