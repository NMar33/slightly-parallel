import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const HOUR = 3600000
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (field: HTMLElement, value: string) => fireEvent.change(field, { target: { value } })
const trials = () => screen.getAllByRole('switch', { name: 'Temporary trial' })
const places = (body: Values) => (body.items as Values[]).map(item => item.workspace as Values)

function open(agents: string[]) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, actions: { [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} } } })
  Object.assign(view.settings, { registry: true, create_roots: ['app/one'] })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ preview: body.preview, items: body.items.map((row: Values) => ({ ...row, expected: {}, parameters: row })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  click('Launch')
  agents.slice(1).forEach(() => click('Add agent'))
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getAllByLabelText('Hub')[0]!, fixture.objects.find(o => o.type === 'Hub')!.id)
  fill(dialog.getAllByLabelText('Role')[0]!, fixture.objects.find(o => o.type === 'Role')!.id)
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Wait' })[0]!)
  expect(dialog.queryByRole('switch', { name: 'Temporary trial' })).toBeNull()
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New folder' })[0]!)
  dialog.getAllByLabelText('Name').forEach((field, i) => fill(field, agents[i]!))
  dialog.getAllByLabelText('Relative path').forEach((field, i) => fill(field, agents[i]!))
  return calls
}

it('asks for the end of a temporary trial and sends the moment it ends', async () => {
  const calls = open(['Vega'])
  expect(trials()[0]).not.toBeChecked()
  fireEvent.click(trials()[0]!)
  expect(screen.getByText(/Nothing is deleted from disk/)).toBeVisible()
  const term = screen.getByLabelText('Duration')
  expect(within(term).queryByText('∞')).toBeNull()
  click('Preview')
  expect(calls).toHaveLength(0)
  fill(term, '3')
  const from = Date.now()
  click('Preview')
  expect(await screen.findByText(/^Temporary trial · Expires/)).toBeVisible()
  const [place] = places(calls[0]!)
  expect(place).toEqual({ type: 'directory', path: 'Vega', temporary: true, expires_at: expect.any(String) })
  expect(Date.parse(String(place!.expires_at))).toBeGreaterThanOrEqual(from + 3 * HOUR)
  expect(Date.parse(String(place!.expires_at))).toBeLessThanOrEqual(Date.now() + 3 * HOUR)
})

it('lets one agent keep its folder when the launch defaults are temporary', async () => {
  const calls = open(['Vega', 'Nova'])
  fireEvent.click(trials()[0]!)
  fill(screen.getAllByLabelText('Duration')[0]!, '1')
  expect(trials()).toHaveLength(3)
  trials().forEach(trial => expect(trial).toBeChecked())
  fireEvent.click(trials()[2]!)
  click('Preview')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.defaults).toMatchObject({ workspace: { temporary: true } })
  expect(places(calls[0]!)).toEqual([
    { type: 'directory', path: 'Vega', temporary: true, expires_at: expect.any(String) },
    { type: 'directory', path: 'Nova', temporary: false, expires_at: null },
  ])
})
