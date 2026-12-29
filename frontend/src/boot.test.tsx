/** The log starts with the application and not with <App />; the app tells it only which page is open, by its pattern. */
import { act, render } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import pages from '../../backend/tests/fixtures/page_routes.json'
import { App, PAGE_ROUTES, pageRoute } from './App'
import { boot } from './boot'
import { termLog } from './features/terminal/telemetry'
import { ThemeProvider } from './providers/ThemeProvider'

const MODE = '/api/terminal/log/mode'
const plain = window.fetch
/** Nothing answers: the app stays at its loading state. */
const asked = vi.fn((_url: unknown) => new Promise<Response>(() => {}))

beforeEach(() => { window.fetch = asked as unknown as typeof fetch })
afterEach(() => { termLog.setMode('off'); window.fetch = plain; asked.mockClear() })

it('names the same pages as the server', () => {
  // The server's own list is checked against this file too (test_termlog.py).
  expect([...PAGE_ROUTES].sort()).toEqual([...pages].sort())
})

it('gives an address as the pattern of its page, and one that is no page as "other"', () => {
  expect(pageRoute('/')).toBe('/')
  expect(pageRoute('/kanban')).toBe('/kanban')
  expect(pageRoute('/term')).toBe('/term')
  expect(pageRoute('/agent/meeting-with-bob')).toBe('/agent/:id')
  expect(pageRoute('/project/alpha')).toBe('/project/:code')
  expect(pageRoute('/prompts/pr_42')).toBe('/prompts/:id')
  for (const address of ['/meeting-with-bob', '/notes/meeting-with-bob', '/project/alpha/plan', '/tour/meeting']) expect(pageRoute(address), address).toBe('other')
})

it('starts no log when the app is rendered, and tells it the pattern of the page', async () => {
  const told = vi.spyOn(termLog, 'page')
  const { unmount } = render(
    <ThemeProvider>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={['/agent/meeting-with-bob?tab=x']}><App /></MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  )
  await act(async () => {})
  expect(told.mock.calls).toEqual([['/agent/:id']])
  expect(asked.mock.calls.map(([url]) => url)).not.toContain(MODE)
  expect(window.fetch).toBe(asked)
  unmount()
  told.mockRestore()
})

it('starts the log once with the application, on a page with no terminal', async () => {
  termLog.mode = 'light'
  const root = document.createElement('div')
  await act(async () => { boot(root) })
  expect(asked.mock.calls.filter(([url]) => url === MODE)).toHaveLength(1)
  expect(window.fetch).not.toBe(asked)
})
