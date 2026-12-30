import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { SETTINGS_QUERY_KEY } from '../../lib/settings'
// Resolve the two lazy modules during collection, before opening a menu.
import './ViewMenu'
import './MirrorScreen'
import { TermApp } from '../aqua/app/TermApp'
import { WindowViews, type WindowTab } from './windowViews'

// The title meters and sidebars have their own refresh timers and requests.
vi.mock('../aqua/app/ResourceMeter', () => ({ ResourceMeter: () => null }))
vi.mock('../aqua/app/UsageSquare', () => ({ UsageSquare: () => null }))
vi.mock('../aqua/app/Clock', () => ({ TitleClock: () => null }))
vi.mock('../aqua/app/sidebars', () => ({ LeftSidebar: () => null, RightSidebar: () => null }))
vi.mock('../terminal/Screen', () => ({
  Screen: ({ project }: { project: string }) => <div data-testid={project} />,
}))

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear() })

const tab: WindowTab = {
  id: 'Atlas', label: 'Atlas', agent_id: 'Nova', project: 'app', state: 'working', kind: 'start',
  command: '', program: '', backend: 'plain', created: '', task_id: '', cwd: '', last_output: 0,
}

it('retains manual groups and view identity and drops links after session reuse', () => {
  const views = new WindowViews(vi.fn())
  const source = { ...tab, group: 'Sol' }
  views.register(source.id, source.project, 'Vega', 1)
  views.open(source, 'site')
  views.open(source, 'site')
  const tabs = views.tabs([source])
  expect(tabs).toHaveLength(1)
  expect(tabs[0]).toMatchObject({ id: source.id, project: 'site', group: undefined, mirror: { sourceId: 'Vega' } })
  expect(views.inWorkspace('p:site', source)?.mirror).toBe(tabs[0].mirror)
  expect(views.source(tabs[0], [source])).toBe(source)
  views.open(tabs[0], 'docs')
  const other = views.tabs([source])[1]
  views.open(other, 'site')
  expect(views.source(tabs[0], [source, other])).toBe(other)
  const another = { ...source, id: 'Astra' }
  views.remember(another, tabs[0])
  expect(views.source(tabs[0], [source, other, another])).toBe(another)
  expect(views.source(tabs[0], [source, other])).toBeUndefined()
  expect(source.group).toBe('Sol')
  views.prune([{ ...source, agent_id: 'Sirius' }])
  expect(views.tabs([source])).toEqual([])
})

async function mount(sessionTab: WindowTab = tab) {
  vi.useFakeTimers()
  const calls: { url: string; body?: Record<string, unknown> }[] = []
  const data: Record<string, unknown> = {
    '/api/terminal/state': { enabled: true, supported: true, projects: { app: 'app', site: 'site' }, tmux: true },
    '/api/terminal/sessions': { sessions: [sessionTab], counts: {} },
    '/api/terminal/groups': { groups: [] },
    '/api/settings': { groups: [{ settings: [{ key: 'agents.multi_agent_development', value: true }] }] },
    '/api/agents/Nova/membership': { agent_id: 'Nova', home: 'app', members: ['site', 'app'] },
    '/api/agentops/ops_read': fixture,
  }
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined
    calls.push({ url, body })
    if (url.endsWith('ops_read') && body?.finish_terminal_id === sessionTab.id) {
      return Response.json({ project: 'app', sessions: [{ session_id: 'Atlas', agent_id: 'Nova',
        affected_teams: [{ team_id: 'Sol', name: 'Vega', project: 'app' }, { team_id: 'Sol', name: 'Vega', project: 'site' }] }] })
    }
    return Response.json(data[url] ?? {}, { status: url in data || url.endsWith('/close') ? 200 : 404 })
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['terminal', 'state'], data['/api/terminal/state'])
  client.setQueryData(['terminal', 'sessions'], data['/api/terminal/sessions'])
  client.setQueryData(['terminal', 'groups'], [])
  client.setQueryData(SETTINGS_QUERY_KEY, data['/api/settings'])
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={['/term']}><TermApp /></MemoryRouter>
  </QueryClientProvider>)
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  return calls
}

const menu = () => {
  const button = screen.getByText('Atlas', { selector: '[data-tab-title]' }).closest('[role="tab"]')!
  expect(button).toBeVisible()
  expect(button).toHaveAccessibleName(/Atlas/)
  fireEvent.contextMenu(button)
}
const choose = async (name: string) => {
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  const item = screen.getByText(name, { selector: '[role="menuitem"]' })
  expect(item).toBeVisible()
  expect(item).toHaveAccessibleName(name)
  fireEvent.click(item)
}

it('opens through a confirmed membership and returns without ending the session', async () => {
  const calls = await mount()
  menu()
  await choose('Open in project')
  await choose('site')
  expect(screen.getByTestId('site')).toBeVisible()
  menu()
  await choose('Back')
  expect(screen.getByTestId('app').closest('.aqua-screen')).toBeTruthy()
  menu()
  await choose('Open in project')
  await choose('site')
  menu()
  await choose('Close this view')
  expect(screen.queryByTestId('site')).toBeNull()
  expect(screen.getByTestId('app').closest('.aqua-screen')).toBeTruthy()
  expect(calls.some(c => c.url.endsWith('/close'))).toBe(false)
})

it('closes a non-team chat terminal in one click without querying finish_terminal_id', async () => {
  const calls = await mount({ ...tab, active_member: false })
  menu()
  await choose('End session')
  expect(screen.queryByText('Checking changes')).toBeNull()
  expect(calls.some(c => c.body?.finish_terminal_id)).toBe(false)
  expect(calls.filter(c => c.url.endsWith('/close'))).toHaveLength(1)
})

it.each([
  ['active team member', { ...tab, active_member: true }],
  ['unknown membership', { ...tab, active_member: undefined }],
])('confirms affected teams via finish_terminal_id for %s', async (_, sessionTab) => {
  const calls = await mount(sessionTab)
  menu()
  await choose('End session')
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  expect(screen.getByText('Vega · app, site')).toBeVisible()
  expect(screen.getByText('Affected teams · 1')).toBeVisible()
  expect(calls.some(c => c.url.endsWith('/close'))).toBe(false)
  const end = screen.getByText('End session', { selector: 'button' })
  expect(end).toBeVisible()
  expect(end).toHaveAccessibleName('End session')
  fireEvent.click(end)
  expect(calls.filter(c => c.url.endsWith('/close'))).toHaveLength(1)
})

it('keeps the original Alt action and only closes the mirror with its own ×', async () => {
  const calls = await mount()
  menu()
  await choose('Open in project')
  await choose('site')
  expect(screen.getByTestId('site')).toBeVisible()
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const alt = () => fireEvent.keyDown(window, { key: 'Alt', code: 'AltLeft', altKey: true })
  alt()
  fireEvent.click(screen.getByRole('button', { name: 'Close this view. The session will keep running.' }))
  expect(screen.queryByTestId('site')).toBeNull()
  expect(calls.some(c => c.url.endsWith('/close'))).toBe(false)
  fireEvent.keyUp(window, { key: 'Alt', code: 'AltLeft' })
  alt()
  fireEvent.click(screen.getByRole('button', { name: 'Close the tab Atlas' }))
  expect(calls.filter(c => c.url.endsWith('/close'))).toHaveLength(1)
})
