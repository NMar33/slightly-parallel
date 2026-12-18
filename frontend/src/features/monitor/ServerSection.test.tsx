/**
 * The server section of the Monitor page: the four numbers, the slow paths, the log, and the copy.
 */

import { describe, it, expect, afterEach, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { ServerSection } from './ServerSection'

const answer = {
  summary: {
    started_at: 1_790_000_000, uptime_s: 4_000, data_root: '/data', log_file: '/x/sp.log', log_file_bytes: 2048,
    log_root: '/x', log_root_source: 'program',
    log_archives: 3, log_archive_bytes: 12 * 1024 * 1024, log_archive_counted_bytes: 7 * 1024 * 1024,
    log_archive_limit_known: true, log_archive_limit_mb: 50, log_archive_limit_is_default: true,
    view_age_ms: 3_000, load_errors: [], rss_mb: 160, threads: 29, records_n: 3, since: 1_790_000_000,
    requests: { n: 2, slow_n: 1, by_path: [
      { path: 'GET /api/sessions/turns', n: 1, p50_ms: 700, max_ms: 700, total_ms: 700, errors: 0 },
      { path: 'GET /api/health', n: 1, p50_ms: 3, max_ms: 3, total_ms: 3, errors: 0 },
    ] },
    rebuilds: { n: 2, p50_ms: 300, max_ms: 500, last_ms: 300 },
    errors_n: 0, warnings_n: 1, slow_request_ms: 300,
  },
  records: [
    { ts: 1_790_000_001, level: 'INFO', logger: 'sp.server', msg: 'req', method: 'GET', path: '/api/health', status: 200, ms: 3 },
    { ts: 1_790_000_002, level: 'WARNING', logger: 'sp.server', msg: 'req', method: 'GET', path: '/api/sessions/turns', status: 200, ms: 700, why: 'slow' },
    { ts: 1_790_000_003, level: 'INFO', logger: 'sp.db', msg: 'views rebuilt: projects=4', ms: 300 },
  ],
}

afterEach(() => { vi.restoreAllMocks() })

describe('ServerSection', () => {
  it('shows the numbers, the slow paths and the log, and copies the text', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/logs/text')) return new Response('# Slightly Parallel health\nplain', { status: 200 })
      if (url.startsWith('/api/logs')) return new Response(JSON.stringify(answer), { status: 200, headers: { 'Content-Type': 'application/json' } })
      return new Response('{}', { status: 200 })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter><ServerSection /></MemoryRouter>
      </QueryClientProvider>,
    )
    await waitFor(() => expect(screen.getByText('well')).toBeTruthy())
    expect(screen.getByText('every file read')).toBeTruthy()
    // What is kept, and apart what the limit counts (the compressed ones) — said as the default while nobody changed it.
    expect(screen.getByText(/3 archives kept, 12 MB · the limit counts 7 of 50 MB \(default\)/)).toBeTruthy()
    expect(screen.getByText('GET /api/sessions/turns')).toBeTruthy()
    expect(screen.getByText(/GET \/api\/sessions\/turns → 200 in 700 ms/)).toBeTruthy()
    expect(screen.getByText(/views rebuilt: projects=4 \(300 ms\)/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /copy the whole page/i })).toBeTruthy()
    const place = document.querySelector('[data-place="server-log"]')
    expect(place?.getAttribute('data-source')).toBe('program')
    expect(place?.textContent).toContain('The server log and its archives are kept in /x')
    expect(place?.textContent).toContain('program folder: written from the first second of start, before the data folder is known')
    expect(document.querySelector('input[value="/x"]')).toBeNull()
  })

  it('notes SP_LOG_DIR when the log folder comes from the environment variable', async () => {
    const viaEnv = { ...answer, summary: { ...answer.summary, log_file: '/custom/logs/sp.log', log_root: '/custom/logs', log_root_source: 'SP_LOG_DIR' } }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/logs/text')) return new Response('plain', { status: 200 })
      if (url.startsWith('/api/logs')) return new Response(JSON.stringify(viaEnv), { status: 200, headers: { 'Content-Type': 'application/json' } })
      return new Response('{}', { status: 200 })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><ServerSection /></MemoryRouter></QueryClientProvider>)
    await waitFor(() => expect(document.querySelector('[data-place="server-log"]')).toBeTruthy())
    const place = document.querySelector('[data-place="server-log"]')
    expect(place?.getAttribute('data-source')).toBe('variable')
    expect(place?.textContent).toContain('The server log and its archives are kept in /custom/logs')
    expect(place?.textContent).toContain('set by the variable SP_LOG_DIR')
  })

  it('does not treat log_file as a directory or invent a source on legacy API payloads', async () => {
    for (const legacyFile of ['/invented/old-log/sp.log', 'D:\\old-log\\sp.log']) {
      cleanup()
      const legacy = { ...answer, summary: { ...answer.summary, log_file: legacyFile, log_root: undefined, log_root_source: undefined } }
      vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.startsWith('/api/logs/text')) return new Response('plain', { status: 200 })
        if (url.startsWith('/api/logs')) return new Response(JSON.stringify(legacy), { status: 200, headers: { 'Content-Type': 'application/json' } })
        return new Response('{}', { status: 200 })
      }))
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
      render(<QueryClientProvider client={qc}><MemoryRouter><ServerSection /></MemoryRouter></QueryClientProvider>)
      await waitFor(() => expect(screen.getByText(new RegExp(legacyFile.replace(/\\/g, '\\\\')))).toBeTruthy())
      expect(document.querySelector('[data-place="server-log"]')).toBeNull()
    }
  })

  it('shows log_root without inventing a source when log_root_source is absent', async () => {
    const noSrc = { ...answer, summary: { ...answer.summary, log_root: '/invented/logs', log_root_source: '' } }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/logs/text')) return new Response('plain', { status: 200 })
      if (url.startsWith('/api/logs')) return new Response(JSON.stringify(noSrc), { status: 200, headers: { 'Content-Type': 'application/json' } })
      return new Response('{}', { status: 200 })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><ServerSection /></MemoryRouter></QueryClientProvider>)
    await waitFor(() => expect(document.querySelector('[data-place="server-log"]')).toBeTruthy())
    const place = document.querySelector('[data-place="server-log"]')
    expect(place?.getAttribute('data-source')).toBe('unknown')
    expect(place?.textContent).toContain('The server log and its archives are kept in /invented/logs')
    expect(place?.textContent).not.toContain('program folder')
    expect(place?.textContent).not.toContain('SP_LOG_DIR')
  })
})

describe('the log archives line', () => {
  it('says that nothing is removed while the limit could not be read', async () => {
    const unread = { ...answer, summary: { ...answer.summary, log_archive_limit_known: false, log_archive_limit_mb: null, log_archive_limit_is_default: false } }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/logs/text')) return new Response('plain', { status: 200 })
      if (url.startsWith('/api/logs')) return new Response(JSON.stringify(unread), { status: 200, headers: { 'Content-Type': 'application/json' } })
      return new Response('{}', { status: 200 })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><ServerSection /></MemoryRouter></QueryClientProvider>)
    await waitFor(() => expect(screen.getByText(/the limit could not be read: no archive is removed/)).toBeTruthy())
  })

  it('shows the reason and never the default number when the limit is unknown', async () => {
    const unread = {
      ...answer,
      summary: {
        ...answer.summary,
        log_archive_limit_known: false,
        log_archive_limit_mb: null,
        log_archive_limit_is_default: false,
        log_archive_limit_reason: 'settings path is a broken link',
      },
    }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.startsWith('/api/logs/text')) return new Response('plain', { status: 200 })
      if (url.startsWith('/api/logs')) return new Response(JSON.stringify(unread), { status: 200, headers: { 'Content-Type': 'application/json' } })
      return new Response('{}', { status: 200 })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter><ServerSection /></MemoryRouter></QueryClientProvider>)
    await waitFor(() => expect(screen.getByText(/the limit is unknown \(settings path is a broken link\): no archive is removed/)).toBeTruthy())
    expect(screen.queryByText(/50 MB/)).toBeNull()
  })
})
