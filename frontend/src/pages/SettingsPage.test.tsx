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

it('shows unknown server log limit with its reason instead of the default number', () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, {
    environment: [], file: '',
    groups: [{ name: 'Storage', settings: [
      {
        key: 'storage.server_log_max_mb',
        label: 'Server log archive limit',
        description: 'Remove the oldest compressed sp.log archives above this total size; the newest one always stays. Use 0 to keep all history.',
        type: 'int',
        default: 50,
        group: 'Storage',
        unit: 'MB',
        minimum: 0,
        maximum: 102400,
        options: [],
        value: null,
        unknown: true,
        unknown_reason: 'settings file is not valid JSON',
      },
    ] }],
  })
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider><MemoryRouter><SettingsPage /></MemoryRouter></ThemeProvider>
    </QueryClientProvider>,
  )
  const input = screen.getByLabelText('Server log archive limit') as HTMLInputElement
  expect(input.value).toBe('')
  expect(input.placeholder).toBe('unknown')
  expect(screen.getByText(/The limit is unknown \(settings file is not valid JSON\): no archive is removed\./)).toBeTruthy()
})
