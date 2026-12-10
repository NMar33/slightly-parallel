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
})
