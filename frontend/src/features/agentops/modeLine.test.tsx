import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { ModeTurnedOn } from './Activity'
import AgentOpsPage from './AgentOpsPage'
import { MODE, projectView } from './snapshot'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.resetModules() })

const hours = (n: number) => new Date(Date.now() - n * 60 * 60 * 1000).toISOString()
const team = fixture.objects.find(o => o.type === 'Team')!
const other = { ...team, id: 'aot_other', name: 'Vega' }
const snapshot = (at: string, ...rows: [string, number, number][]) => ({ ...fixture, objects: [...fixture.objects, other],
  mode_enabled: { at, teams: rows.map(([team_id, waited, waiting]) => ({ team_id, waited, waiting })) } })
const line = () => screen.queryByText(/Team mode turned on/)

it.each([
  ['names the teams that waited and what waits now', hours(1), [[team.id, 2, 0], ['aot_other', 1, 1]], `3 were waiting: ${team.name} 2, Vega 1 · 1 waiting now`],
  ['leaves out a team nothing waited for', hours(1), [[team.id, 1, 0], ['aot_other', 0, 0]], `1 was waiting: ${team.name} 1`],
  ['says that nothing waited', hours(1), [[team.id, 0, 0]], 'nothing was waiting'],
  ['stays after a day while something waits', hours(30), [[team.id, 0, 2]], 'nothing was waiting · 2 waiting now'],
] as [string, string, [string, number, number][], string][])('%s', (_, at, rows, text) => {
  render(<ModeTurnedOn view={projectView(snapshot(at, ...rows) as never)} />)
  expect(line()!.textContent).toMatch(new RegExp('^Team mode turned on .+ · ' + text + '$'))
})

it('is gone a day later when nothing waits, and without the server’s record', () => {
  const { container } = render(<>
    <ModeTurnedOn view={projectView(snapshot(hours(25), [team.id, 3, 0]) as never)} />
    <ModeTurnedOn view={projectView({ ...fixture, mode_enabled: null } as never)} />
    <ModeTurnedOn view={projectView({ ...fixture, mode_enabled: undefined } as never)} />
  </>)
  expect(container).toBeEmptyDOMElement()
})

it('stands above the graph where the page opens', async () => {
  vi.stubGlobal('fetch', async (path: string) => path === '/api/settings'
    ? Response.json({ groups: [{ settings: [{ key: MODE, value: true }] }] })
    : Response.json(path.includes('/api/agentops/') ? snapshot(hours(1), [team.id, 2, 0]) : { projects: [{ code: 'app' }] }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  const graph = await screen.findByRole('region', { name: team.name })
  expect(line()!.compareDocumentPosition(graph) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

it('reads as one Russian sentence', async () => {
  vi.resetModules()
  const i18n = await import('../../i18n')
  await i18n.loadDictionaries()
  i18n.setLangForTests('ru')
  const { ModeTurnedOn } = await import('./Activity')
  const { projectView } = await import('./snapshot')
  render(<ModeTurnedOn view={projectView(snapshot(hours(1), [team.id, 3, 1]) as never)} />)
  expect(screen.getByText(/Командный режим включён/).textContent).toMatch(new RegExp(`ждало 3: ${team.name} 3 · сейчас ждёт 1$`))
})
