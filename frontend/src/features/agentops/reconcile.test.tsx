import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import * as terminal from '../../lib/terminal'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

const team = fixture.objects.find(o => o.type === 'Team')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const unsettled = { ...failed, version: 4, failed_step: 'identity', error: 'reconciliation_required', reason: 'No confirmed SP identity',
  session_id: 't0000001', parameters: { key: 's', name: 'Sirius', workspace: { type: 'worktree', path: 'Sirius', branch: 'Sirius' } } }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

function mount(allowed: string[], answer: Values = {}, blocked: Record<string, { reason: string }> = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === failed.id ? unsettled : o),
    actions: { [team.id]: { allowed: ['spawn'], blocked: {} }, [failed.id]: { allowed, blocked } } })
  vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
    calls.push(JSON.parse(String(init.body)))
    return Response.json({ items: [{ ...unsettled, ...answer }] })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByText(/Agents 3/))
  return calls
}

it('checks the first terminal without offering another start or another folder', async () => {
  const calls = mount(['reconcile'], { reason: 'Terminal exit is unconfirmed' })
  expect(screen.queryByRole('button', { name: /Retry/ })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Open terminal' })).toBeNull()
  click('Check launch · Sirius')
  expect(screen.queryByLabelText('Relative path')).toBeNull()
  click('Check launch')
  expect(await screen.findByRole('status')).toHaveTextContent(
    'Terminal exit is unconfirmed · If you no longer need this launch, close its terminal and check again.')
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ retry: failed.id, expected_version: 4, items: [{ name: 'Sirius', workspace: { path: 'Sirius' } }] })
})

it('names the way out without repeating a reason that the launch already shows', async () => {
  const calls = mount(['reconcile'])
  click('Check launch · Sirius')
  click('Check launch')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((await screen.findByRole('status')).textContent).toMatch(/^If you no longer need this launch/)
  expect(screen.getAllByText(/No confirmed SP identity/)).toHaveLength(1)
})

it('opens the terminal only when the server says it can be opened', () => {
  const show = vi.spyOn(terminal, 'showTerminal').mockImplementation(() => {})
  mount(['reconcile', 'open_terminal'])
  click('Open terminal')
  expect(show).toHaveBeenCalledWith('t0000001')
})

it('returns to an ordinary retry once the first terminal has ended', () => {
  mount(['retry'])
  expect(screen.getByRole('button', { name: 'Retry · Sirius' })).toBeEnabled()
  expect(screen.queryByRole('button', { name: /Check launch/ })).toBeNull()
})

it('names the state of the first assignment in the interface language', async () => {
  vi.resetModules()
  const i18n = await import('../../i18n')
  await i18n.loadDictionaries()
  i18n.setLangForTests('ru')
  const { ItemResult } = await import('./LaunchResults')
  render(<ItemResult item={{ key: 's', name: 'Sirius', stage: 'ready', start: 'go', assignment_id: 'a', assignment: 'sent', parameters: {} }} />)
  expect(screen.getByText(/Поручение · Отправлено/)).toBeInTheDocument()
})
