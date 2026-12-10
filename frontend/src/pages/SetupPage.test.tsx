import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import SetupPage from './SetupPage'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const info = {
  app_root: '/m', contract_path: '/m/SLIGHTLY-PARALLEL.md', contract_exists: true, data_root: '/data', example: { project: 'shopfront', enabled: false, present: false, building: false, error: '' }, api_url: 'http://x',
  integrations: [{ project: 'shop', path: '/work/shop', created_date: '2610-01', status: 'stale', hooks: true, git: true }],
  data_projects: [], codex: { state: 'absent', config: '~/.codex/config.toml' },
  adapters: { claude_verified: true, opencode_verified: false, codex_verified: false, cursor_verified: false },
}

describe('SetupPage', () => {
  it('shows conflict copies and warns before switching to a synced folder', async () => {
    const writes: Array<Record<string, unknown>> = []
    const sync = { provider: 'Dropbox', root: '/shared' }
    const conflict = '/data/tasks (1).csv'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      let status = 200
      let body: unknown = { projects: [], agents: [] }
      if (url === '/api/setup/data-root') {
        const input = JSON.parse(String(init?.body))
        writes.push(input)
        status = input.allow_sync ? 200 : 409
        body = input.allow_sync ? { data_root: input.path } : { detail: 'Synced folder', sync, local: '/local' }
      } else if (url === '/api/setup/storage-safety') {
        body = { sync: null, conflicts: [conflict] }
      } else if (url === '/api/setup/info') {
        body = info
      }
      return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><SetupPage /></MemoryRouter></QueryClientProvider>)
    expect(await screen.findByText(conflict)).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox', { name: 'Data root path' }), { target: { value: '/shared/work' } })
    fireEvent.click(screen.getByRole('button', { name: /^Change$/ }))
    expect(await screen.findByText('Dropbox synchronizes /shared')).toBeInTheDocument()
    expect(writes).toEqual([{ path: '/shared/work' }])
    fireEvent.click(screen.getByRole('button', { name: 'Use this synced folder' }))
    await waitFor(() => expect(writes).toEqual([{ path: '/shared/work' }, { path: '/shared/work', allow_sync: true }]))
  })

  it("Re-integrate sends the row's project and folder, not the empty form", async () => {
    const posted: Array<Record<string, unknown>> = []
    const notice = 'Legacy Codex notify is still configured globally. Project hooks capture this folder when available.'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posted.push(JSON.parse(String(init.body)))
        const results = [{ file: '~/.codex/config.toml', action: 'unchanged', content: '', notice }]
        const body = { dry_run: false, project_code: 'shop', project_dir: '/work/shop', results }
        return { ok: true, status: 200, json: async () => body }
      }
      const body = url.startsWith('/api/setup/info') ? info : { projects: [], agents: [] }
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><SetupPage /></MemoryRouter></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: 'Re-integrate' }))
    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0]).toMatchObject({ project_code: 'shop', project_dir: '/work/shop', dry_run: false })
    expect(await screen.findByText(notice)).toBeInTheDocument()
  })

  it('offers OpenCode watcher exclusions with preview and writes only after explicit click', async () => {
    const posted: Array<Record<string, unknown>> = []
    const previewJson = JSON.stringify({ watcher: { ignore: ['.worktrees', '.worktrees/**'] } }, null, 2) + '\n'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const input = JSON.parse(String(init.body))
        posted.push(input)
        const withOffer = !input.write_opencode_watch_ignores
        const body = {
          dry_run: Boolean(input.dry_run),
          project_code: 'shop',
          project_dir: '/work/shop',
          results: [{ file: '/work/shop/opencode.json', action: withOffer ? 'unchanged' : 'updated', content: withOffer ? '{}' : previewJson }],
          ...(withOffer
            ? {
                opencode_watch_offer: {
                  worktrees: 3,
                  file: '/work/shop/opencode.json',
                  action: 'updated',
                  patterns: ['.worktrees', '.worktrees/**'],
                  content: previewJson,
                },
              }
            : {}),
        }
        return { ok: true, status: 200, json: async () => body }
      }
      const body = url.startsWith('/api/setup/info') ? info : { projects: [], agents: [] }
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><SetupPage /></MemoryRouter></QueryClientProvider>)

    fireEvent.click(await screen.findByRole('button', { name: 'Re-integrate' }))
    expect(await screen.findByText('OpenCode will also watch 3 working folders — add them to its ignore list?')).toBeInTheDocument()
    expect(screen.getByTestId('opencode-watch-offer')).toHaveTextContent('.worktrees/**')
    expect(posted).toHaveLength(1)
    expect(posted[0]).not.toHaveProperty('write_opencode_watch_ignores')

    fireEvent.click(screen.getByRole('button', { name: 'Add to ignore list' }))
    await waitFor(() => expect(posted).toHaveLength(2))
    expect(posted[1]).toMatchObject({
      project_code: 'shop',
      project_dir: '/work/shop',
      write_opencode_watch_ignores: true,
      autostart: false,
      shortcut: false,
      dry_run: false,
    })
    await waitFor(() => expect(screen.queryByTestId('opencode-watch-offer')).not.toBeInTheDocument())
  })

  it('keeps Preview strictly dry_run when accepting the OpenCode offer until Integrate is clicked', async () => {
    const posted: Array<Record<string, unknown>> = []
    const previewJson = JSON.stringify({ watcher: { ignore: ['.worktrees', '.worktrees/**'] } }, null, 2) + '\n'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const input = JSON.parse(String(init.body))
        posted.push(input)
        const withOffer = !input.write_opencode_watch_ignores
        const body = {
          dry_run: Boolean(input.dry_run),
          project_code: String(input.project_code),
          project_dir: String(input.project_dir),
          results: [{ file: '/work/demo/opencode.json', action: withOffer ? 'unchanged' : 'created', content: withOffer ? '{}' : previewJson }],
          ...(withOffer
            ? {
                opencode_watch_offer: {
                  worktrees: 2,
                  file: '/work/demo/opencode.json',
                  action: 'created',
                  patterns: ['.worktrees', '.worktrees/**'],
                  content: previewJson,
                },
              }
            : {}),
        }
        return { ok: true, status: 200, json: async () => body }
      }
      const body = url.startsWith('/api/setup/info') ? info : { projects: [], agents: [] }
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><SetupPage /></MemoryRouter></QueryClientProvider>)

    fireEvent.change(await screen.findByRole('textbox', { name: 'Project code' }), { target: { value: 'demo' } })
    fireEvent.change(screen.getByRole('textbox', { name: 'Project folder' }), { target: { value: '/work/demo' } })

    fireEvent.click(screen.getByRole('button', { name: 'Preview' }))
    expect(await screen.findByText('OpenCode will also watch 2 working folders — add them to its ignore list?')).toBeInTheDocument()
    expect(posted).toHaveLength(1)
    expect(posted[0]).toMatchObject({ project_code: 'demo', project_dir: '/work/demo', dry_run: true })
    expect(posted[0]).not.toHaveProperty('write_opencode_watch_ignores')

    fireEvent.click(screen.getByRole('button', { name: 'Add to ignore list' }))
    await waitFor(() => expect(posted).toHaveLength(2))
    expect(posted[1]).toMatchObject({
      project_code: 'demo',
      project_dir: '/work/demo',
      dry_run: true,
      write_opencode_watch_ignores: true,
    })
    await waitFor(() => expect(screen.queryByTestId('opencode-watch-offer')).not.toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: 'Integrate' }))
    await waitFor(() => expect(posted).toHaveLength(3))
    expect(posted[2]).toMatchObject({
      project_code: 'demo',
      project_dir: '/work/demo',
      dry_run: false,
      write_opencode_watch_ignores: true,
    })
  })
})
