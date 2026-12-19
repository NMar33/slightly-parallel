import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'

import { ThemeProvider } from '../providers/ThemeProvider'
import SettingsPage from './SettingsPage'
import { ProjectMemorySwitch } from '../features/chats/ChatMemoryPanel'
import { SETTINGS_QUERY_KEY, type SettingSpec, type SettingsPayload } from '../lib/settings'
import { DANGEROUS_SETTINGS } from '../features/settings/dangerousSettings'
import ruPages from '../i18n/ru/pages.json'

function numberSetting(key: string, label: string, value: number, extra: Partial<SettingSpec> = {}): SettingSpec {
  return {
    key,
    label,
    value,
    type: 'int',
    description: '',
    default: value,
    group: 'Storage',
    minimum: 1,
    maximum: null,
    options: [],
    unit: 'MiB',
    ...extra,
  }
}

function boolSetting(key: string, label: string, value: boolean, extra: Partial<SettingSpec> = {}): SettingSpec {
  return {
    key,
    label,
    value,
    type: 'bool',
    description: '',
    default: value,
    group: 'Backups',
    minimum: null,
    maximum: null,
    options: [],
    unit: '',
    ...extra,
  }
}

function choiceSetting(
  key: string,
  label: string,
  value: string,
  options: string[],
  extra: Partial<SettingSpec> = {},
): SettingSpec {
  return {
    key,
    label,
    value,
    type: 'choice',
    description: '',
    default: value,
    group: 'Terminal',
    minimum: null,
    maximum: null,
    options,
    unit: '',
    ...extra,
  }
}

function textSetting(key: string, label: string, value: string, extra: Partial<SettingSpec> = {}): SettingSpec {
  return {
    key,
    label,
    value,
    type: 'text',
    description: '',
    default: '',
    group: 'Backups',
    minimum: null,
    maximum: null,
    options: [],
    unit: '',
    ...extra,
  }
}

function renderSettings(payload: SettingsPayload) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, payload)
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <MemoryRouter>
          <SettingsPage />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
  return client
}

function stubSettingsFetch(
  onSave?: (values: Record<string, unknown>) => Promise<Response> | Response,
) {
  const calls: Array<{ url: string; method: string; body: unknown }> = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, method, body })
      if (url.endsWith('/api/settings') && method === 'POST') {
        const values = (body as { values: Record<string, unknown> }).values
        if (onSave) return await onSave(values)
        return new Response(JSON.stringify({ values }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (url.endsWith('/api/setup/data-root') && method === 'POST') {
        return new Response(JSON.stringify({ data_root: (body as { path: string }).path }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(
        JSON.stringify({
          groups: [],
          environment: [],
          file: '',
          programs: [],
          prompts: [],
          projects: [],
          conflicts: [],
          sync: null,
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      )
    }),
  )
  return calls
}

afterEach(() => vi.unstubAllGlobals())

it.each([2, 3])('renders storage groups and checks the saved limit at %i MiB', (size) => {
  stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    typing_history_bytes: size * 1024 ** 2,
    groups: [
      {
        name: 'Storage',
        settings: [
          numberSetting('storage.typing_high_mb', 'Compact work history above', 2),
          numberSetting('storage.limits_high_mb', 'Trim plan limit history above', 36),
        ],
      },
    ],
  })
  const headings = screen.getAllByRole('heading', { level: 3 }).map((el) => el.textContent)
  const content = headings.indexOf('Messages, work history and trash')
  expect(content).toBeGreaterThanOrEqual(0)
  expect(headings.indexOf('Service records')).toBeGreaterThan(content)
  expect(Boolean(screen.queryByText(/Work history exceeds the limit/))).toBe(size > 2)
})

it('shows unknown server log limit with its reason instead of the default number', () => {
  stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Storage',
        settings: [
          {
            key: 'storage.server_log_max_mb',
            label: 'Server log archive limit',
            description:
              'Remove the oldest compressed sp.log archives above this total size; the newest one always stays. Use 0 to keep all history.',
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
        ],
      },
    ],
  })
  const input = screen.getByLabelText('Server log archive limit') as HTMLInputElement
  expect(input.value).toBe('')
  expect(input.placeholder).toBe('unknown')
  expect(
    screen.getByText(/The limit is unknown \(settings file is not valid JSON\): no archive is removed\./),
  ).toBeTruthy()
})

it('auto-saves checkboxes and selects immediately with no Save button and shows Saved', async () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '/tmp/settings.json',
    groups: [
      {
        name: 'Backups',
        settings: [boolSetting('mirror.enabled', 'Git backup', false)],
      },
      {
        name: 'Terminal',
        settings: [choiceSetting('terminal.keep', 'Keep terminals alive', 'plain', ['plain', 'tmux'])],
      },
    ],
  })

  expect(screen.queryByRole('button', { name: /^Save/ })).toBeNull()
  expect(screen.queryByRole('button', { name: /Discard/ })).toBeNull()
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()

  fireEvent.click(screen.getByRole('checkbox', { name: 'Git backup' }))
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves).toHaveLength(1)
    expect(saves[0].body).toEqual({ values: { 'mirror.enabled': true } })
  })
  const mirrorRow = document.querySelector('[data-setting-row="mirror.enabled"]') as HTMLElement
  await waitFor(() => expect(within(mirrorRow).getByRole('status').textContent).toBe('Saved'))

  fireEvent.change(screen.getByRole('combobox', { name: 'Keep terminals alive' }), {
    target: { value: 'tmux' },
  })
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves).toHaveLength(2)
    expect(saves[1].body).toEqual({ values: { 'terminal.keep': 'tmux' } })
  })
  expect(screen.getByRole('button', { name: 'Undo (2)' })).toBeTruthy()
})

it('commits text and number fields on Enter/blur, rejects invalid input without POST, and reverts on Escape', async () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 75, {
            minimum: 1,
            maximum: 99,
            unit: '%',
          }),
          textSetting('general.note', 'Note', 'initial'),
        ],
      },
    ],
  })

  const numInput = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement

  // Invalid value (above max) highlights field and sends no POST.
  fireEvent.change(numInput, { target: { value: '150' } })
  fireEvent.blur(numInput)
  expect(numInput.getAttribute('aria-invalid')).toBe('true')
  expect(screen.getByRole('alert').textContent).toContain('Must be at most 99.')
  expect(calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')).toHaveLength(0)

  // Escape reverts to last saved value and clears error.
  fireEvent.keyDown(numInput, { key: 'Escape' })
  expect(numInput.value).toBe('75')
  expect(screen.queryByRole('alert')).toBeNull()

  // Valid Enter commits once; subsequent blur does not send a second POST.
  fireEvent.change(numInput, { target: { value: '80' } })
  fireEvent.keyDown(numInput, { key: 'Enter' })
  fireEvent.blur(numInput)
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves).toHaveLength(1)
    expect(saves[0].body).toEqual({ values: { 'terminal.resource_yellow': 80 } })
  })

  // Text field saves on blur.
  const textInput = screen.getByLabelText('Note') as HTMLInputElement
  fireEvent.change(textInput, { target: { value: 'updated' } })
  fireEvent.blur(textInput)
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves).toHaveLength(2)
    expect(saves[1].body).toEqual({ values: { 'general.note': 'updated' } })
  })
})

it('serializes rapid clicks through the single queue with zero lost updates', async () => {
  const resolvers: Array<() => void> = []
  let inFlight = 0
  let maxInFlight = 0
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    inFlight += 1
    maxInFlight = Math.max(maxInFlight, inFlight)
    received.push(values)
    await new Promise<void>((resolve) => {
      resolvers.push(resolve)
    })
    inFlight -= 1
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
          boolSetting('terminal.resource_color', 'Color resource bars by load', false),
          boolSetting('terminal.resource_yellow_enabled', 'Yellow resource level', false),
        ],
      },
    ],
  })

  // Click all three rapidly while the first request is still pending.
  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Color resource bars by load' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Yellow resource level' }))

  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received).toEqual([{ 'terminal.resource_meter': true }])
  expect(maxInFlight).toBe(1)

  resolvers.shift()!()
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received).toEqual([
    { 'terminal.resource_meter': true },
    { 'terminal.resource_color': true },
  ])

  resolvers.shift()!()
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received).toEqual([
    { 'terminal.resource_meter': true },
    { 'terminal.resource_color': true },
    { 'terminal.resource_yellow_enabled': true },
  ])

  resolvers.shift()!()
  await waitFor(() => expect(inFlight).toBe(0))
  expect(maxInFlight).toBe(1)
  expect(screen.getByRole('button', { name: 'Undo (3)' })).toBeTruthy()
})

it('shows Undo only after server confirmation and disables Undo while writes are in flight', async () => {
  const resolvers: Array<() => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    await new Promise<void>((resolve) => {
      resolvers.push(resolve)
    })
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
          boolSetting('terminal.resource_color', 'Color resource bars by load', false),
        ],
      },
    ],
  })

  const box1 = screen.getByRole('checkbox', { name: 'Show resource indicators' }) as HTMLInputElement
  const box2 = screen.getByRole('checkbox', { name: 'Color resource bars by load' }) as HTMLInputElement

  // Unconfirmed write is not pushed to Undo until the server confirms it.
  fireEvent.click(box1)
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()

  resolvers.shift()!()
  await waitFor(() => {
    const btn = screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement
    expect(btn.disabled).toBe(false)
  })

  // While a second write is in flight, Undo stays visible but disabled until it settles.
  fireEvent.click(box2)
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(true)

  resolvers.shift()!()
  await waitFor(() => {
    const btn = screen.getByRole('button', { name: 'Undo (2)' }) as HTMLButtonElement
    expect(btn.disabled).toBe(false)
  })
})

it('undoes one change at a time in LIFO order and drops failed writes from the undo stack', async () => {
  let failNext = false
  const calls = stubSettingsFetch((values) => {
    if (failNext) {
      failNext = false
      return new Response(JSON.stringify({ detail: 'Rejected by server' }), {
        status: 422,
        headers: { 'content-type': 'application/json' },
      })
    }
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 75, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const box = screen.getByRole('checkbox', { name: 'Show resource indicators' }) as HTMLInputElement
  const num = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement

  // Step 1: toggle checkbox
  fireEvent.click(box)
  await waitFor(() => expect(box.checked).toBe(true))

  // Step 2: change number
  fireEvent.change(num, { target: { value: '82' } })
  fireEvent.keyDown(num, { key: 'Enter' })
  await waitFor(() => {
    expect(calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')).toHaveLength(2)
  })
  expect(screen.getByRole('button', { name: 'Undo (2)' })).toBeTruthy()

  // Step 3: server rejects next edit -> reverts optimistic value and does not inflate undo stack
  failNext = true
  fireEvent.change(num, { target: { value: '88' } })
  fireEvent.keyDown(num, { key: 'Enter' })
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('Rejected by server'))
  expect(num.value).toBe('82')
  expect(screen.getByRole('button', { name: 'Undo (2)' })).toBeTruthy()

  // First Undo reverts ONLY the number (82 -> 75), keeping checkbox true.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (2)' }))
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves[saves.length - 1].body).toEqual({ values: { 'terminal.resource_yellow': 75 } })
  })
  expect(num.value).toBe('75')
  expect(box.checked).toBe(true)
  expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy()

  // Second Undo reverts the checkbox (true -> false) and hides the Undo button.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => {
    const saves = calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')
    expect(saves[saves.length - 1].body).toEqual({ values: { 'terminal.resource_meter': false } })
  })
  expect(box.checked).toBe(false)
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()
})

it('asks confirmation before saving dangerous changes and skips POST on Cancel', async () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/srv/old-data' }],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [
          boolSetting('backup.enabled', 'Automatic backups', true),
          numberSetting('backup.horizon_days', 'Backup retention', 30, { unit: 'days' }),
          textSetting('backup.folder', 'Data backups folder', '/srv/backups-a'),
        ],
      },
      {
        name: 'Terminal',
        settings: [
          choiceSetting('terminal.keep', 'Keep terminals alive', 'tmux', ['tmux', 'plain']),
        ],
      },
    ],
  })

  const postCount = () =>
    calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST').length

  // 1. Disabling automatic backups opens ConfirmDialog; Cancel keeps it checked.
  const backupBox = screen.getByRole('checkbox', { name: 'Automatic backups' }) as HTMLInputElement
  fireEvent.click(backupBox)
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(backupBox.checked).toBe(true)
  expect(postCount()).toBe(0)

  // Confirm applies the disabling change.
  fireEvent.click(backupBox)
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(postCount()).toBe(1))
  expect(backupBox.checked).toBe(false)

  // 2. Raising retention (30 -> 60) is safe and saves immediately without a dialog.
  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  fireEvent.change(retention, { target: { value: '60' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect(postCount()).toBe(2))

  // 3. Lowering retention (60 -> 7) opens ConfirmDialog; Cancel reverts the input to 60.
  fireEvent.change(retention, { target: { value: '7' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(retention.value).toBe('60')
  expect(postCount()).toBe(2)

  // 4. Changing backup folder asks confirmation.
  const folder = screen.getByLabelText('Data backups folder') as HTMLInputElement
  fireEvent.change(folder, { target: { value: '/srv/backups-b' } })
  fireEvent.blur(folder)
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(postCount()).toBe(3))

  // 5. Switching terminal.keep to 'plain' asks confirmation.
  const keep = screen.getByRole('combobox', { name: 'Keep terminals alive' }) as HTMLSelectElement
  fireEvent.change(keep, { target: { value: 'plain' } })
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(keep.value).toBe('tmux')
  expect(postCount()).toBe(3)

  // 6. DataRootCard on SettingsPage asks confirmation before switching data folder.
  const rootInput = screen.getByLabelText('Data root path') as HTMLInputElement
  fireEvent.change(rootInput, { target: { value: '/srv/new-data' } })
  fireEvent.click(screen.getByRole('button', { name: 'Change' }))
  expect(screen.getByRole('dialog')).toBeTruthy()
  expect(calls.filter((c) => c.url.endsWith('/api/setup/data-root'))).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Switch data folder' }))
  await waitFor(() => {
    expect(calls.filter((c) => c.url.endsWith('/api/setup/data-root') && c.method === 'POST')).toHaveLength(1)
  })
})

it('translates every dangerous setting reason into Russian', () => {
  const dict = ruPages as Record<string, unknown>
  const missing = Object.entries(DANGEROUS_SETTINGS)
    .filter(([, rule]) => !(rule.reason in dict))
    .map(([key]) => key)
  expect(missing).toEqual([])
})

it('does not POST when Escape blurs a focused field after typing a valid number', async () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 75, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const input = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  input.focus()
  fireEvent.change(input, { target: { value: '82' } })
  fireEvent.keyDown(input, { key: 'Escape' })

  expect(input.value).toBe('75')
  expect(calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')).toHaveLength(0)
})

it('rejects relative backup/mirror folders and invalid cross-field bounds before ConfirmDialog or POST', () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [
          textSetting('backup.folder', 'Data backups folder', ''),
          textSetting('mirror.folder', 'Git backup folder', ''),
        ],
      },
      {
        name: 'Storage',
        settings: [
          numberSetting('storage.typing_low_mb', 'Compact work history down to', 100),
          numberSetting('storage.typing_high_mb', 'Compact work history above', 200),
        ],
      },
    ],
  })

  const backupFolder = screen.getByLabelText('Data backups folder') as HTMLInputElement
  fireEvent.change(backupFolder, { target: { value: 'invented/relative' } })
  fireEvent.keyDown(backupFolder, { key: 'Enter' })

  expect(backupFolder.getAttribute('aria-invalid')).toBe('true')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByRole('alert').textContent).toContain('full path')

  const mirrorFolder = screen.getByLabelText('Git backup folder') as HTMLInputElement
  fireEvent.change(mirrorFolder, { target: { value: 'relative/mirrors' } })
  fireEvent.blur(mirrorFolder)
  expect(mirrorFolder.getAttribute('aria-invalid')).toBe('true')
  expect(screen.queryByRole('dialog')).toBeNull()

  const high = screen.getByLabelText('Compact work history above') as HTMLInputElement
  fireEvent.change(high, { target: { value: '80' } })
  fireEvent.keyDown(high, { key: 'Enter' })
  expect(high.getAttribute('aria-invalid')).toBe('true')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')).toHaveLength(0)
})

it('never coalesces a forward edit across another key or an in-flight Undo', async () => {
  const resolvers: Array<() => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    await new Promise<void>((resolve) => {
      resolvers.push(resolve)
    })
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 10, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const num = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  // 10 -> 20 succeeds first.
  fireEvent.change(num, { target: { value: '20' } })
  fireEvent.keyDown(num, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!()
  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })

  // Start Undo -> 10 (in flight), then queue 30 behind it, then toggle another key, then 40.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.change(num, { target: { value: '30' } })
  fireEvent.keyDown(num, { key: 'Enter' })
  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))
  fireEvent.change(num, { target: { value: '40' } })
  fireEvent.keyDown(num, { key: 'Enter' })

  for (let i = 0; i < 4; i += 1) {
    await waitFor(() => expect(resolvers).toHaveLength(1))
    resolvers.shift()!()
  }

  await waitFor(() => {
    expect(received).toEqual([
      { 'terminal.resource_yellow': 20 },
      { 'terminal.resource_yellow': 10 },
      { 'terminal.resource_yellow': 30 },
      { 'terminal.resource_meter': true },
      { 'terminal.resource_yellow': 40 },
    ])
  })
  expect(num.value).toBe('40')
})

it('re-anchors Undo after a 422 rejection or server normalization of an earlier in-flight write', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 75, {
            minimum: 1,
            maximum: 99,
          }),
          numberSetting('terminal.resource_red', 'Red resource threshold', 90, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const yellow = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  // 75 -> 80 in flight, 80 -> 82 queued.
  fireEvent.change(yellow, { target: { value: '80' } })
  fireEvent.keyDown(yellow, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(yellow, { target: { value: '82' } })
  fireEvent.keyDown(yellow, { key: 'Enter' })

  // Reject 80 with 422, then accept 82.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 80' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 82 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'terminal.resource_yellow': 75 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 75 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  // Server normalization: 90 -> 92 normalized to 93, 92 -> 95 queued; Undo must send 93.
  const red = screen.getByLabelText('Red resource threshold') as HTMLInputElement
  fireEvent.change(red, { target: { value: '92' } })
  fireEvent.keyDown(red, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.change(red, { target: { value: '95' } })
  fireEvent.keyDown(red, { key: 'Enter' })

  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_red': 93 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_red': 95 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => expect(screen.getByRole('button', { name: 'Undo (2)' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Undo (2)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'terminal.resource_red': 93 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_red': 93 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
})

it('asks confirmation when Undo moves a setting in a dangerous direction and preserves the stack on Cancel', async () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [
          boolSetting('backup.enabled', 'Automatic backups', false),
          numberSetting('backup.horizon_days', 'Backup retention', 10, { unit: 'days' }),
        ],
      },
    ],
  })

  const postCount = () =>
    calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST').length

  // Enable backup.enabled (false -> true is safe, no dialog).
  const box = screen.getByRole('checkbox', { name: 'Automatic backups' }) as HTMLInputElement
  fireEvent.click(box)
  await waitFor(() => expect(postCount()).toBe(1))
  expect(box.checked).toBe(true)

  // Undo would disable backup.enabled (true -> false) -> must open ConfirmDialog.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(box.checked).toBe(true)
  expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy()
  expect(postCount()).toBe(1)

  // Confirming Undo disables it and clears the stack.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(postCount()).toBe(2))
  expect(box.checked).toBe(false)
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()

  // Raising retention (10 -> 30) is safe; Undo lowers (30 -> 10) -> must confirm.
  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  fireEvent.change(retention, { target: { value: '30' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  await waitFor(() => expect(postCount()).toBe(3))

  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  expect(screen.getByRole('dialog')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(retention.value).toBe('30')
  expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy()
})

it('shares one serialized queue across SettingsPage unmount and remount', async () => {
  const resolvers: Array<() => void> = []
  let inFlight = 0
  let maxInFlight = 0
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    inFlight += 1
    maxInFlight = Math.max(maxInFlight, inFlight)
    received.push(values)
    await new Promise<void>((resolve) => {
      resolvers.push(resolve)
    })
    inFlight -= 1
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  const payload: SettingsPayload = {
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 10, {
            minimum: 1,
            maximum: 99,
          }),
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
        ],
      },
    ],
  }

  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, payload)

  const ui = () => (
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <MemoryRouter>
          <SettingsPage />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  )

  const first = render(ui())
  const num1 = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  // Instance 1 starts 20 (in flight) and queues a second field.
  fireEvent.change(num1, { target: { value: '20' } })
  fireEvent.keyDown(num1, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))

  // Leave /settings and come back while the first POST is still in flight.
  first.unmount()
  render(ui())

  const num2 = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  fireEvent.change(num2, { target: { value: '40' } })
  fireEvent.keyDown(num2, { key: 'Enter' })

  // Still only 1 POST in flight; order must remain 20 -> meter -> 40.
  expect(maxInFlight).toBe(1)
  expect(received).toEqual([{ 'terminal.resource_yellow': 20 }])

  for (let i = 0; i < 3; i += 1) {
    await waitFor(() => expect(resolvers).toHaveLength(1))
    resolvers.shift()!()
  }

  await waitFor(() => expect(inFlight).toBe(0))
  expect(maxInFlight).toBe(1)
  expect(received).toEqual([
    { 'terminal.resource_yellow': 20 },
    { 'terminal.resource_meter': true },
    { 'terminal.resource_yellow': 40 },
  ])
})

it('drops queued settings edits when switching the active data folder so folder B is not mutated', async () => {
  const resolvers: Array<() => void> = []
  let activeRoot = '/srv/folder-a'
  const writesByRoot: Array<{ root: string; values: Record<string, unknown> }> = []

  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      if (url.endsWith('/api/settings') && method === 'POST') {
        const values = (body as { values: Record<string, unknown> }).values
        writesByRoot.push({ root: activeRoot, values })
        await new Promise<void>((resolve) => {
          resolvers.push(resolve)
        })
        return new Response(JSON.stringify({ values }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (url.endsWith('/api/setup/data-root') && method === 'POST') {
        activeRoot = (body as { path: string }).path
        return new Response(JSON.stringify({ data_root: activeRoot }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(
        JSON.stringify({
          groups: [],
          environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: activeRoot }],
          file: '',
          programs: [],
          prompts: [],
          projects: [],
          conflicts: [],
          sync: null,
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      )
    }),
  )

  renderSettings({
    environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/srv/folder-a' }],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
          boolSetting('terminal.resource_color', 'Color resource bars by load', false),
        ],
      },
    ],
  })

  // In folder A: first POST stays pending, second edit sits in the queue.
  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Color resource bars by load' }))

  // Switch data folder to B and confirm.
  const rootInput = screen.getByLabelText('Data root path') as HTMLInputElement
  fireEvent.change(rootInput, { target: { value: '/srv/folder-b' } })
  fireEvent.click(screen.getByRole('button', { name: 'Change' }))
  fireEvent.click(screen.getByRole('button', { name: 'Switch data folder' }))
  await waitFor(() => expect(activeRoot).toBe('/srv/folder-b'))

  // Release folder A's delayed first POST: queued second edit must NOT fire into folder B.
  resolvers.shift()!()
  await new Promise((resolve) => setTimeout(resolve, 20))

  expect(writesByRoot).toEqual([
    { root: '/srv/folder-a', values: { 'terminal.resource_meter': true } },
  ])
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()
})

it('confirms the real re-anchored Undo target after delayed 422 without phantom Undo entries', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [numberSetting('backup.horizon_days', 'Backup retention', 10, { unit: 'days' })],
      },
    ],
  })

  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  // 10 -> 20 in flight, 20 -> 30 queued: nothing confirmed yet, so Undo is not offered.
  fireEvent.change(retention, { target: { value: '20' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.change(retention, { target: { value: '30' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull()

  // 20 gets 422, 30 succeeds -> Undo must ask confirmation for 30 -> 10 (never unconfirmed 20).
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 20' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 30 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  const dialog = screen.getByRole('dialog')
  expect(dialog.textContent).toContain('30 → 10')

  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'backup.horizon_days': 10 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 10 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull())
})

it('preserves chronological Undo order when an in-flight Undo fails with 422 while a newer edit is queued', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'General',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 10, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const num = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  // 10 -> 20 succeeds.
  fireEvent.change(num, { target: { value: '20' } })
  fireEvent.keyDown(num, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 20 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })

  // Start Undo -> 10 (in flight), while it hangs queue 30.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.change(num, { target: { value: '30' } })
  fireEvent.keyDown(num, { key: 'Enter' })

  // Undo -> 10 gets 422, then 30 succeeds -> stack must be [10->20, 20->30].
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Undo rejected' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 30 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (2)' }) as HTMLButtonElement).disabled).toBe(false)
  })

  // First Undo must revert 30 -> 20 (NOT 10).
  fireEvent.click(screen.getByRole('button', { name: 'Undo (2)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'terminal.resource_yellow': 20 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 20 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  // Second Undo reverts 20 -> 10.
  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'terminal.resource_yellow': 10 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_yellow': 10 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(screen.queryByRole('button', { name: /^Undo/ })).toBeNull())
})

it('preserves Undo stack and saved value when a data-folder switch is rejected with 422', async () => {
  const settingsPosts: Array<Record<string, unknown>> = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      if (url.endsWith('/api/settings') && method === 'POST') {
        const values = (body as { values: Record<string, unknown> }).values
        settingsPosts.push(values)
        return new Response(JSON.stringify({ values }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (url.endsWith('/api/setup/data-root') && method === 'POST') {
        return new Response(JSON.stringify({ detail: 'Folder does not exist' }), {
          status: 422,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(
        JSON.stringify({
          groups: [],
          environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/srv/folder-a' }],
          file: '',
          programs: [],
          prompts: [],
          projects: [],
          conflicts: [],
          sync: null,
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      )
    }),
  )

  renderSettings({
    environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/srv/folder-a' }],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 75, {
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const yellow = screen.getByLabelText('Yellow resource threshold') as HTMLInputElement
  fireEvent.change(yellow, { target: { value: '82' } })
  fireEvent.keyDown(yellow, { key: 'Enter' })
  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })

  // Attempt invalid data-folder switch (returns 422): Undo (1) and 82 must stay intact.
  const rootInput = screen.getByLabelText('Data root path') as HTMLInputElement
  fireEvent.change(rootInput, { target: { value: '/srv/missing-folder' } })
  fireEvent.click(screen.getByRole('button', { name: 'Change' }))
  fireEvent.click(screen.getByRole('button', { name: 'Switch data folder' }))

  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })
  expect(yellow.value).toBe('82')

  // Undo still works and reverts 82 -> 75.
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => {
    expect(settingsPosts).toEqual([
      { 'terminal.resource_yellow': 82 },
      { 'terminal.resource_yellow': 75 },
    ])
  })
})

it('validates Reset to default against cross-field bounds without sending POST', () => {
  const calls = stubSettingsFetch()
  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Terminal',
        settings: [
          numberSetting('terminal.resource_yellow', 'Yellow resource threshold', 94, {
            default: 75,
            minimum: 1,
            maximum: 99,
          }),
          numberSetting('terminal.resource_red', 'Red resource threshold', 99, {
            default: 90,
            minimum: 1,
            maximum: 99,
          }),
        ],
      },
    ],
  })

  const redRow = document.querySelector('[data-setting-row="terminal.resource_red"]') as HTMLElement
  const redInput = within(redRow).getByLabelText('Red resource threshold') as HTMLInputElement
  const resetBtn = within(redRow).getByRole('button', { name: /default: 90/ })

  fireEvent.click(resetBtn)
  expect(redInput.getAttribute('aria-invalid')).toBe('true')
  expect(within(redRow).getByRole('alert').textContent).toContain('Must be above 94.')
  expect(calls.filter((c) => c.url.endsWith('/api/settings') && c.method === 'POST')).toHaveLength(0)
})

it('re-checks live value on ConfirmDialog Apply when an in-flight write fails with 422 while dialog is open', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [numberSetting('backup.horizon_days', 'Backup retention', 10, { unit: 'days' })],
      },
    ],
  })

  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  // 10 -> 30 (safe, in flight), then enter 20 -> opens ConfirmDialog for 30 -> 20.
  fireEvent.change(retention, { target: { value: '30' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(retention, { target: { value: '20' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.getByRole('dialog').textContent).toContain('30 → 20')

  // While dialog is open, POST 30 fails with 422 -> live value reverts to 10.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 30' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('Rejected 30'))

  // Clicking Apply must re-check live value (10 -> 20 is safe), save 20 with from=10,
  // and subsequent Undo must target 10 (never rejected 30).
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'backup.horizon_days': 20 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 20 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (1)' }) as HTMLButtonElement).disabled).toBe(false)
  })
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  expect(screen.getByRole('dialog').textContent).toContain('20 → 10')
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'backup.horizon_days': 10 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 10 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
})

it('asks new confirmation instead of sending queued edit when re-anchoring after 422 makes it dangerous', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [numberSetting('backup.horizon_days', 'Backup retention', 30, { unit: 'days' })],
      },
    ],
  })

  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  // 1. Saved 30 -> confirm 10 (POST 10 stays pending).
  fireEvent.change(retention, { target: { value: '10' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.getByRole('dialog').textContent).toContain('30 → 10')
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))

  // 2. While POST 10 hangs, enter 20 (looks safe relative to optimistic 10).
  fireEvent.change(retention, { target: { value: '20' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.queryByRole('dialog')).toBeNull()

  // 3. POST 10 returns 422 -> re-anchoring turns 20 into dangerous 30 -> 20:
  //    must NOT send POST 20; must open ConfirmDialog for 30 -> 20 instead.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 10' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => {
    expect(screen.getByRole('dialog').textContent).toContain('30 → 20')
  })
  expect(received).toEqual([{ 'backup.horizon_days': 10 }])

  // Cancel leaves value at 30 with no second POST.
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(retention.value).toBe('30')
  expect(received).toEqual([{ 'backup.horizon_days': 10 }])
})

it('reads live spec value on ConfirmDialog Apply after an in-flight write succeeds or normalizes', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [numberSetting('backup.horizon_days', 'Backup retention', 10, { unit: 'days' })],
      },
    ],
  })

  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  // 1. Saved 10 -> POST 20 stays pending; enter 15 -> dialog opens for 20 -> 15.
  fireEvent.change(retention, { target: { value: '20' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(retention, { target: { value: '15' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.getByRole('dialog').textContent).toContain('20 → 15')

  // 2. Before Apply, POST 20 SUCCEEDS (patchSettingsPayload creates a fresh spec with value=20).
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 20 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy())

  // 3. Apply must read the live spec (20), commit (15, from=20), so Undo returns 20 (NOT stale 10).
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'backup.horizon_days': 15 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 15 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => {
    expect((screen.getByRole('button', { name: 'Undo (2)' }) as HTMLButtonElement).disabled).toBe(false)
  })
  fireEvent.click(screen.getByRole('button', { name: 'Undo (2)' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))
  expect(received[received.length - 1]).toEqual({ 'backup.horizon_days': 20 })
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 20 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  // 4. Normalization while dialog open: POST 25 normalized to 28 while 25 -> 18 dialog is open.
  fireEvent.change(retention, { target: { value: '25' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  await waitFor(() => expect(resolvers).toHaveLength(1))
  fireEvent.change(retention, { target: { value: '18' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  expect(screen.getByRole('dialog').textContent).toContain('25 → 18')

  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 28 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(0))

  // Apply detects live 28 !== 25 and re-opens confirmation for 28 -> 18 without sending POST yet.
  const countBefore = received.length
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  expect(screen.getByRole('dialog').textContent).toContain('28 → 18')
  expect(received).toHaveLength(countBefore)
})

it('drops superseded reconfirm when a newer queued edit for the same key runs after 422', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [
          numberSetting('backup.horizon_days', 'Backup retention', 30, { unit: 'days' }),
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
        ],
      },
    ],
  })

  const retention = screen.getByLabelText('Backup retention') as HTMLInputElement
  // Confirmed 30 -> POST 10 pending; queue 20, toggle another key, queue 40.
  fireEvent.change(retention, { target: { value: '10' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(retention, { target: { value: '20' } })
  fireEvent.keyDown(retention, { key: 'Enter' })
  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))
  fireEvent.change(retention, { target: { value: '40' } })
  fireEvent.keyDown(retention, { key: 'Enter' })

  // POST 10 fails 422; superseded 20 must not leave a stale 30 -> 20 dialog once 40 succeeds.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 10' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_meter': true } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 40 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => expect(retention.value).toBe('40'))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(received).toEqual([
    { 'backup.horizon_days': 10 },
    { 'terminal.resource_meter': true },
    { 'backup.horizon_days': 40 },
  ])
})

it('queues multiple reconfirm dialogs across different settings without losing earlier ones', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [
          numberSetting('backup.horizon_days', 'Backup retention', 30, { unit: 'days' }),
          numberSetting('backup.keep_manual', 'Manual backups kept', 50, { unit: 'backups' }),
          boolSetting('terminal.resource_meter', 'Show resource indicators', false),
        ],
      },
    ],
  })

  const horizon = screen.getByLabelText('Backup retention') as HTMLInputElement
  const manual = screen.getByLabelText('Manual backups kept') as HTMLInputElement

  // Confirm 30 -> 10 (pending), queue 20 for horizon, confirm 50 -> 15, toggle meter, queue 25 for manual.
  fireEvent.change(horizon, { target: { value: '10' } })
  fireEvent.keyDown(horizon, { key: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(horizon, { target: { value: '20' } })
  fireEvent.keyDown(horizon, { key: 'Enter' })

  fireEvent.change(manual, { target: { value: '15' } })
  fireEvent.keyDown(manual, { key: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))

  fireEvent.click(screen.getByRole('checkbox', { name: 'Show resource indicators' }))

  fireEvent.change(manual, { target: { value: '25' } })
  fireEvent.keyDown(manual, { key: 'Enter' })

  // Return 422 for horizon=10, then 422 for manual=15, then 200 for meter.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 10' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 15' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(resolvers).toHaveLength(1))
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'terminal.resource_meter': true } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  // First reconfirm dialog must show 30 -> 20; dismissing it must reveal 50 -> 25.
  await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('30 → 20'))
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

  await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('50 → 25'))
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('opens reconfirm dialog when server normalization on success makes a queued edit dangerous', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Backups',
        settings: [numberSetting('backup.horizon_days', 'Backup retention', 30, { unit: 'days' })],
      },
    ],
  })

  const horizon = screen.getByLabelText('Backup retention') as HTMLInputElement
  // Saved 30 -> confirm 10 (pending), queue 20 (safe relative to 10).
  fireEvent.change(horizon, { target: { value: '10' } })
  fireEvent.keyDown(horizon, { key: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(horizon, { target: { value: '20' } })
  fireEvent.keyDown(horizon, { key: 'Enter' })

  // Server answers 200 with normalized 25 -> queued 20 is now dangerous 25 -> 20.
  resolvers.shift()!(
    new Response(JSON.stringify({ values: { 'backup.horizon_days': 25 } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

  await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('25 → 20'))
  expect(received).toEqual([{ 'backup.horizon_days': 10 }])
  expect(horizon.value).toBe('25')
})

it('re-validates cross-field bounds on ConfirmDialog Apply when a paired in-flight write fails with 422', async () => {
  const resolvers: Array<(res: Response) => void> = []
  const received: Array<Record<string, unknown>> = []

  stubSettingsFetch(async (values) => {
    received.push(values)
    return await new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Storage',
        settings: [
          numberSetting('storage.typing_low_mb', 'Compact work history down to', 95),
          numberSetting('storage.typing_high_mb', 'Compact work history above', 100),
        ],
      },
    ],
  })

  const low = screen.getByLabelText('Compact work history down to') as HTMLInputElement
  const high = screen.getByLabelText('Compact work history above') as HTMLInputElement

  // Confirm low = 85 (pending), then open confirmation for high = 90.
  fireEvent.change(low, { target: { value: '85' } })
  fireEvent.keyDown(low, { key: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  await waitFor(() => expect(resolvers).toHaveLength(1))

  fireEvent.change(high, { target: { value: '90' } })
  fireEvent.keyDown(high, { key: 'Enter' })
  expect(screen.getByRole('dialog').textContent).toContain('100 → 90')

  // low = 85 fails with 422 -> live low reverts to 95.
  resolvers.shift()!(
    new Response(JSON.stringify({ detail: 'Rejected 85' }), {
      status: 422,
      headers: { 'content-type': 'application/json' },
    }),
  )
  await waitFor(() => expect(low.value).toBe('95'))

  // Clicking Apply for high = 90 must fail local cross-field validation (90 <= 95) without POST.
  fireEvent.click(screen.getByRole('button', { name: 'Apply change' }))
  const highRow = document.querySelector('[data-setting-row="storage.typing_high_mb"]') as HTMLElement
  expect(within(highRow).getByRole('alert').textContent).toContain('Must be above 95.')
  expect(received).toEqual([{ 'storage.typing_low_mb': 85 }])
})

it('disables only the pending project row in ChatMemoryProjects while its write is in flight', async () => {
  const projectState: Record<string, { mode: 'inherit' | 'on' | 'off'; enabled: boolean }> = {
    alpha: { mode: 'on', enabled: true },
    beta: { mode: 'off', enabled: false },
  }
  const pendingPosts: Record<string, Array<() => void>> = { alpha: [], beta: [] }

  const payload: SettingsPayload = {
    file: '/tmp/data/settings.json',
    groups: [
      {
        name: 'Chat memory',
        settings: [
          boolSetting('memory.enabled', 'Chat memory', false, {
            description: 'Keep structured memory for chats.',
            group: 'Chat memory',
          }),
        ],
      },
    ],
    environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/tmp/data' }],
  }

  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = init?.method ?? 'GET'
    if (url.endsWith('/api/settings')) {
      return Promise.resolve(new Response(JSON.stringify(payload), { status: 200, headers: { 'content-type': 'application/json' } }))
    }
    if (url.endsWith('/api/projects/memory') && method === 'GET') {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            global_enabled: false,
            projects: Object.entries(projectState).map(([project, st]) => ({
              project,
              own: st.mode === 'inherit' ? null : st.enabled,
              mode: st.mode,
              enabled: st.enabled,
              source: st.mode === 'inherit' ? 'global' : 'project',
            })),
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      )
    }
    const postMatch = url.match(/\/api\/projects\/([^/]+)\/memory$/)
    if (postMatch && method === 'POST') {
      const project = decodeURIComponent(postMatch[1])
      const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
      const nextMode = body.enabled === null ? 'inherit' : (body.enabled ? 'on' : 'off')
      const nextEnabled = Boolean(body.enabled)
      return new Promise<Response>((resolve) => {
        pendingPosts[project].push(() => {
          projectState[project] = { mode: nextMode, enabled: nextEnabled }
          resolve(
            new Response(
              JSON.stringify({
                project,
                own: body.enabled,
                mode: nextMode,
                enabled: nextEnabled,
                source: nextMode === 'inherit' ? 'global' : 'project',
              }),
              { status: 200, headers: { 'content-type': 'application/json' } },
            ),
          )
        })
      })
    }
    return Promise.resolve(new Response(JSON.stringify({ programs: [], groups: [], environment: [] }), { status: 200, headers: { 'content-type': 'application/json' } }))
  }))

  renderSettings(payload)

  const alphaRow = await waitFor(() => {
    const el = document.querySelector('[data-memory-project="alpha"]') as HTMLElement | null
    expect(el).not.toBeNull()
    return el!
  })
  const betaRow = document.querySelector('[data-memory-project="beta"]') as HTMLElement

  const alphaOff = within(alphaRow).getByRole('radio', { name: 'off' }) as HTMLButtonElement
  const alphaOn = within(alphaRow).getByRole('radio', { name: 'on' }) as HTMLButtonElement
  const betaOn = within(betaRow).getByRole('radio', { name: 'on' }) as HTMLButtonElement

  fireEvent.click(alphaOff)
  await waitFor(() => {
    expect(pendingPosts.alpha.length).toBe(1)
    expect(alphaOn.disabled).toBe(true)
    expect(alphaOff.disabled).toBe(true)
  })
  // A second click on alpha must not send a racing POST; beta stays interactive.
  fireEvent.click(alphaOn)
  expect(pendingPosts.alpha.length).toBe(1)
  expect(betaOn.disabled).toBe(false)

  pendingPosts.alpha.shift()!()
  await waitFor(() => {
    expect(alphaOff.getAttribute('aria-checked')).toBe('true')
    expect(alphaOn.disabled).toBe(false)
  })
})

it('shares in-flight project memory lock between ProjectMemorySwitch and SettingsPage ChatMemoryProjects', async () => {
  const projectState: Record<string, { mode: 'inherit' | 'on' | 'off'; enabled: boolean }> = {
    alpha: { mode: 'on', enabled: true },
    beta: { mode: 'off', enabled: false },
  }
  const pendingPosts: Record<string, Array<() => void>> = { alpha: [], beta: [] }

  const payload: SettingsPayload = {
    file: '/tmp/data/settings.json',
    groups: [
      {
        name: 'Chat memory',
        settings: [
          boolSetting('memory.enabled', 'Chat memory', false, {
            description: 'Keep structured memory for chats.',
            group: 'Chat memory',
          }),
        ],
      },
    ],
    environment: [{ key: 'SCAN_DATA_ROOT', label: 'Data folder', value: '/tmp/data' }],
  }

  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = init?.method ?? 'GET'
    if (url.endsWith('/api/settings')) {
      return Promise.resolve(new Response(JSON.stringify(payload), { status: 200, headers: { 'content-type': 'application/json' } }))
    }
    if (url.endsWith('/api/projects/memory') && method === 'GET') {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            global_enabled: false,
            projects: Object.entries(projectState).map(([project, st]) => ({
              project,
              own: st.mode === 'inherit' ? null : st.enabled,
              mode: st.mode,
              enabled: st.enabled,
              source: st.mode === 'inherit' ? 'global' : 'project',
            })),
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      )
    }
    const singleMatch = url.match(/\/api\/projects\/([^/]+)\/memory$/)
    if (singleMatch && method === 'GET') {
      const project = decodeURIComponent(singleMatch[1])
      const st = projectState[project]
      return Promise.resolve(
        new Response(
          JSON.stringify({
            project,
            own: st.mode === 'inherit' ? null : st.enabled,
            mode: st.mode,
            enabled: st.enabled,
            source: st.mode === 'inherit' ? 'global' : 'project',
            global_enabled: false,
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      )
    }
    if (singleMatch && method === 'POST') {
      const project = decodeURIComponent(singleMatch[1])
      const body = JSON.parse(String(init?.body ?? '{}')) as { enabled: boolean | null }
      const nextMode = body.enabled === null ? 'inherit' : (body.enabled ? 'on' : 'off')
      const nextEnabled = Boolean(body.enabled)
      return new Promise<Response>((resolve) => {
        pendingPosts[project].push(() => {
          projectState[project] = { mode: nextMode, enabled: nextEnabled }
          resolve(
            new Response(
              JSON.stringify({
                project,
                own: body.enabled,
                mode: nextMode,
                enabled: nextEnabled,
                source: nextMode === 'inherit' ? 'global' : 'project',
              }),
              { status: 200, headers: { 'content-type': 'application/json' } },
            ),
          )
        })
      })
    }
    return Promise.resolve(new Response(JSON.stringify({ programs: [], groups: [], environment: [] }), { status: 200, headers: { 'content-type': 'application/json' } }))
  }))

  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, payload)
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <MemoryRouter>
          <ProjectMemorySwitch project="alpha" />
          <SettingsPage />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )

  const projectSwitch = await waitFor(() => {
    const el = document.querySelector('[data-project-memory-switch="alpha"]') as HTMLElement | null
    expect(el).not.toBeNull()
    expect(within(el!).getByRole('radio', { name: 'On' }).getAttribute('aria-checked')).toBe('true')
    return el!
  })
  const alphaRow = await waitFor(() => {
    const el = document.querySelector('[data-memory-project="alpha"]') as HTMLElement | null
    expect(el).not.toBeNull()
    return el!
  })
  const betaRow = document.querySelector('[data-memory-project="beta"]') as HTMLElement

  const switchOff = within(projectSwitch).getByRole('radio', { name: 'Off' }) as HTMLButtonElement
  const rowOn = within(alphaRow).getByRole('radio', { name: 'on' }) as HTMLButtonElement
  const rowOff = within(alphaRow).getByRole('radio', { name: 'off' }) as HTMLButtonElement
  const betaOn = within(betaRow).getByRole('radio', { name: 'on' }) as HTMLButtonElement

  fireEvent.click(switchOff)
  await waitFor(() => {
    expect(pendingPosts.alpha.length).toBe(1)
    expect(rowOn.disabled).toBe(true)
    expect(rowOff.disabled).toBe(true)
  })
  // Clicking On in SettingsPage while ProjectMemorySwitch's Off is in flight must not send a second POST; beta stays free.
  fireEvent.click(rowOn)
  expect(pendingPosts.alpha.length).toBe(1)
  expect(betaOn.disabled).toBe(false)

  pendingPosts.alpha.shift()!()
  await waitFor(() => {
    expect(switchOff.getAttribute('aria-checked')).toBe('true')
    expect(rowOff.getAttribute('aria-checked')).toBe('true')
    expect(rowOn.disabled).toBe(false)
  })
})

it('validates and saves float settings as numeric JSON values and translates compact memory keys', async () => {
  for (const k of [
    'Compaction memory budget',
    'Default token budget used by memory_context on compact and handover.',
    'Compaction focus message count',
    'Default number of recent dialogue units boosted on compact and handover.',
    'Compaction focus boost',
    'Default score boost applied to recent dialogue units on compact and handover.',
    'Memory read telemetry',
    'Record operational memory_context read, expand, and bypass events (contains zero chat text).',
    'Keep memory telemetry events for',
    'Retention horizon in days for operational memory_reads.jsonl events.',
    'Save textless Offline Replay snapshots',
    'Save compact numeric feature snapshots (.json.gz, zero chat text, excluded from backups) for Offline Replay.',
    'Keep Offline Replay snapshots for',
    'Retention horizon in days for textless memory_replay snapshots.',
    'Weight calibration hints',
    'Show an [SP Memory] hint when a model over-assigns weight 4 without invalidations or zeroes most turns (15-turn cooldown).',
    'Memory online experiment',
    'Enable the deterministic 3-arm online memory parameter experiment configured in settings.json.',
    'Freeze memory experiment',
    'Temporarily freeze experiment arm overrides and serve default memory parameters.',
    'Memory experiment reader limit',
    'Maximum unique reader chats enrolled in an active memory experiment.',
    'unit:chats',
    'Enter a number.',
  ]) {
    expect(typeof (ruPages as Record<string, unknown>)[k], k).toBe('string')
  }

  const received: Array<Record<string, unknown>> = []
  stubSettingsFetch(async (values) => {
    received.push(values)
    return new Response(JSON.stringify({ values }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })

  renderSettings({
    environment: [],
    file: '',
    groups: [
      {
        name: 'Chat memory',
        settings: [
          numberSetting('memory.compact_focus_boost', 'Compaction focus boost', 1.5, {
            type: 'float',
            group: 'Chat memory',
            minimum: 0,
            maximum: 10,
            unit: '',
            default: 1.5,
          }),
        ],
      },
    ],
  })

  const input = screen.getByLabelText('Compaction focus boost') as HTMLInputElement
  expect(input.value).toBe('1.5')
  expect(input.getAttribute('step')).toBe('any')

  // Reject out-of-range and malformed float strings without posting.
  fireEvent.change(input, { target: { value: '12.5' } })
  fireEvent.keyDown(input, { key: 'Enter' })
  expect(screen.getByRole('alert').textContent).toContain('Must be at most 10.')
  expect(received).toHaveLength(0)

  fireEvent.change(input, { target: { value: '1.2.3' } })
  fireEvent.keyDown(input, { key: 'Enter' })
  expect(screen.getByRole('alert').textContent).toContain('Enter a number.')
  expect(received).toHaveLength(0)

  // Valid float posts a real JS number (never a string) to /api/settings and supports Reset/Undo.
  fireEvent.change(input, { target: { value: '1.75' } })
  fireEvent.keyDown(input, { key: 'Enter' })
  await waitFor(() => expect(received).toHaveLength(1))
  expect(received[0]).toEqual({ 'memory.compact_focus_boost': 1.75 })
  expect(typeof received[0]!['memory.compact_focus_boost']).toBe('number')

  await waitFor(() => expect(screen.getByRole('button', { name: 'Undo (1)' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Undo (1)' }))
  await waitFor(() => expect(received).toHaveLength(2))
  expect(received[1]).toEqual({ 'memory.compact_focus_boost': 1.5 })
})
