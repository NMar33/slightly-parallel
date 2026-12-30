import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TermApp } from '../aqua/app/TermApp'

vi.mock('../terminal/Screen', () => ({
  Screen: ({ sid }: { sid: string }) => <div data-testid={sid} />,
}))

const atlas = { id: 'atlas', agent_id: 'atlas', label: 'Atlas', state: 'working', project: 'app', group: 'manual' }
const nova = { ...atlas, id: 'nova', agent_id: 'nova', label: 'Nova', group: '' }
const routes: Record<string, unknown> = {
  '/api/terminal/state': { enabled: true, supported: true, projects: { app: 'app' }, tmux: true },
  '/api/terminal/sessions': { sessions: [atlas, nova], counts: {} },
  '/api/terminal/groups': { groups: [{ id: 'manual', name: 'Vega', project: 'app', color: 2 }] },
}
beforeEach(() => {
  localStorage.clear()
  localStorage.setItem('sp-aqua-collapsed-tab-groups', '["manual"]')
  localStorage.setItem('sp-aqua-tab-order', '{"p:app":["nova","atlas"]}')
  vi.stubGlobal('fetch', async (url: string) => new Response(JSON.stringify(routes[url] ?? {}), {
    status: url in routes ? 200 : 404, headers: { 'Content-Type': 'application/json' },
  }))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
})

function terminal(data: Parameters<typeof projectView>[0] = { ...fixture, team_mode: false }) {
  routes['/api/settings'] = { groups: [{ settings: [{ key: 'agents.multi_agent_development', value: data.team_mode }] }] }
  routes['/api/agentops/ops_read'] = data
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/term?ws=app']}>
    <TermApp />
  </MemoryRouter></QueryClientProvider>)
}

it('retains the original strip, menu and window preferences without team mode', async () => {
  terminal()
  await screen.findByRole('button', { name: 'Vega' })
  const strip = screen.getByRole('tablist', { name: 'Chats' }).closest('[data-window-tabs]')!
  fireEvent.contextMenu(screen.getByRole('tab', { name: /Nova/ }))
  expect(screen.queryByRole('radio', { name: 'Team' })).toBeNull()
  expect({
    controls: Array.from(strip.querySelectorAll('button'), el => [el.getAttribute('aria-label'), el.textContent]),
    menu: screen.getAllByRole('menuitem').map(el => el.textContent),
    preferences: Object.fromEntries(Object.entries(localStorage).filter(([k]) => k.startsWith('sp-aqua-'))),
  }).toMatchInlineSnapshot(`
    {
      "controls": [
        [
          "Nova · working",
          "Nova",
        ],
        [
          "Vega",
          "Vega1",
        ],
        [
          "Tab group settings: Vega",
          "",
        ],
        [
          "New terminal",
          "",
        ],
        [
          "Choose what to open",
          "",
        ],
      ],
      "menu": [
        "Rename…",
        "New group from this tab…",
        "Add to tab group Vega",
        "Open on the right",
        "Detach into its own window",
        "Close the terminal",
      ],
      "preferences": {
        "sp-aqua-collapsed-tab-groups": "["manual"]",
        "sp-aqua-tab-order": "{"p:app":["nova","atlas"]}",
        "sp-aqua-ws-tabs": "{"p:app":"atlas"}",
      },
    }
  `)
})

it('keeps the active screen and manual layout through two team views of one session', async () => {
  const data = projectView(fixture)
  const team = data.teams[0]!
  const member = team.hubs.flatMap(h => h.members).find(m => m.name === 'Atlas')!
  const copy = { ...team, id: 'sol', name: 'Sol' }
  const mirror = fixture.objects.map(row => {
    const id = 'sol-' + row.id
    if (row.type === 'Team') return { ...row, id: copy.id, name: copy.name }
    if (row.type === 'Hub') return { ...row, id, team_id: copy.id }
    if (row.type === 'Participation') return { ...row, id, hub_id: 'sol-' + row.hub_id }
    return null
  }).filter(row => row !== null)
  const current = { ...atlas, last_output: 1, id: member.terminal, agent_id: member.id }
  const previous = routes['/api/terminal/sessions']
  routes['/api/terminal/sessions'] = { sessions: [current, nova], counts: {} }
  try {
    terminal({ ...fixture, objects: [...fixture.objects, ...mirror] })
    const initial = await screen.findByTestId(member.terminal!)
    const choose = (name: string) => fireEvent.click(screen.getByRole('radio', { name }))
    const graph = () => screen.getByRole('tab', { name: 'Team graph: ' + team.name })
    expect(await screen.findByRole('tab', { name: 'Team graph: ' + team.name })).toBeVisible()
    choose('Team')
    const expand = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
    expect(screen.queryByRole('tab', { name: /Atlas/ })).toBeNull()
    expect(screen.getByRole('tab', { name: /Nova/ })).toBeVisible()
    expand(team.name)
    expand(copy.name)
    const sol = () => within(screen.getByRole('group', { name: 'Sol' })).getByRole('tab', { name: /Atlas/ })
    fireEvent.click(sol())
    expect(sol()).toHaveAttribute('aria-selected', 'true')
    expect(screen.getAllByRole('tab', { selected: true })).toHaveLength(1)
    fireEvent.click(graph())
    const panel = within(screen.getByRole('region', { name: team.name }))
    expect(panel.getByRole('table', { name: 'Who works where' })).toBeVisible()
    expect(panel.getAllByText('started').length).toBeGreaterThan(0)
    expect(panel.getAllByText('waiting').length).toBeGreaterThan(0)
    fireEvent.click(panel.getByText(/Launch failed/))
    expect(panel.getByText(/Path occupied/)).toBeVisible()
    fireEvent.click(panel.getAllByRole('button', { name: 'Atlas' })[0]!)
    choose('Group')
    expect(screen.getByRole('button', { name: 'Vega' })).toHaveAttribute('aria-expanded', 'false')
    expect(localStorage.getItem('sp-aqua-tab-order')).toBe('{"p:app":["nova","atlas"]}')
    expect(localStorage.getItem('sp-aqua-collapsed-tab-groups')).toBe('["manual"]')
    choose('Team')
    expect(sol()).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByTestId(member.terminal!)).toBe(initial)
  } finally {
    routes['/api/terminal/sessions'] = previous
  }
})

it('projects a permitted terminal from a second project without changing the session', async () => {
  const data = projectView(fixture)
  const agent = data.agents[0]!
  const previous = routes['/api/terminal/sessions']
  routes['/api/terminal/sessions'] = { sessions: [
    { ...atlas, agent_id: agent.id, id: agent.terminal, project: 'site' }, nova,
  ], counts: {} }
  try {
    terminal({ ...fixture, objects: fixture.objects.map(o => o.type === 'Team' ? { ...o, projects: ['app', 'site'] } : o) })
    fireEvent.click(await screen.findByRole('radio', { name: 'Team' }))
    fireEvent.click(screen.getByRole('button', { name: data.teams[0]!.name }))
    expect(screen.getByRole('tab', { name: /Atlas/ })).toBeVisible()
    expect(screen.getByTestId('nova')).toBeVisible()
    fireEvent.click(screen.getByRole('radio', { name: 'Group' }))
    expect(screen.queryByRole('tab', { name: /Atlas/ })).toBeNull()
  } finally {
    routes['/api/terminal/sessions'] = previous
  }
})
