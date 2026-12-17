import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'

import { ThemeProvider } from '../providers/ThemeProvider'
import SettingsPage from './SettingsPage'
import { SETTINGS_QUERY_KEY, type SettingSpec } from '../lib/settings'

function numberSetting(key: string, label: string, value: number): SettingSpec {
  return { key, label, value, type: 'int', description: '', default: value,
    group: 'Storage', minimum: 1, maximum: null, options: [], unit: 'MiB' }
}

afterEach(() => vi.unstubAllGlobals())

it.each([2, 3])('renders storage groups and checks the saved limit at %i MiB', (size) => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, {
    environment: [], file: '', typing_history_bytes: size * 1024 ** 2,
    groups: [{ name: 'Storage', settings: [
      numberSetting('storage.typing_high_mb', 'Compact work history above', 2),
      numberSetting('storage.limits_high_mb', 'Trim plan limit history above', 36),
    ] }],
  })
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider><MemoryRouter><SettingsPage /></MemoryRouter></ThemeProvider>
    </QueryClientProvider>,
  )
  const headings = screen.getAllByRole('heading', { level: 3 }).map(el => el.textContent)
  const content = headings.indexOf('Messages, work history and trash')
  expect(content).toBeGreaterThanOrEqual(0)
  expect(headings.indexOf('Service records')).toBeGreaterThan(content)
  expect(Boolean(screen.queryByText(/Work history exceeds the limit/))).toBe(size > 2)
})
