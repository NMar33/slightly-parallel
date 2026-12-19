/**
 * Backups page — the ladder shows its gaps, and restore costs a typed name.
 *
 * Both are the point of the page rather than decoration: a backup list that
 * only shows what exists cannot show what is missing, and the one control
 * here that destroys data must not be reachable by a mis-click on a column
 * of similar-looking dates.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import { loadDictionaries, setLangForTests } from '../i18n'
import BackupsPage from './BackupsPage'

const said = vi.hoisted(() => Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }))
vi.mock('sonner', () => ({ toast: said }))

const DAY = 86_400_000

function archive(name: string, agoDays: number, extra: Record<string, unknown> = {}) {
  return {
    name,
    at: new Date(Date.now() - agoDays * DAY).toISOString(),
    kind: 'auto',
    bytes: 26_214_400,
    label: '',
    files: 736,
    sha256: 'abc123',
    pinned: false,
    reasons: [],
    ...extra,
  }
}

const STATE = {
  data_root: '/data/00-agents',
  backup_root: '/data/00-agents-backups',
  enabled: true,
  every_hours: 6,
  keep: { horizon_days: 90, manual: 10 },
  excluded: ['*.lock'],
  rungs: [
    { name: 'a day', days: 1 },
    { name: '3 days', days: 3 },
    { name: 'a week', days: 7 },
    { name: '2 weeks', days: 14 },
    { name: 'a month', days: 30 },
    { name: '3 months', days: 90 },
  ],
  source: { files: 736, bytes: 32_505_856, mtime: 1 },
  due: false,
  due_reason: 'next in 210 min',
  archives: [
    archive('2609-07-151833__auto', 0, { reasons: ['newest', 'a day'] }),
    archive('2609-05-120000__auto', 2, { reasons: ['3 days'] }),
    archive('2608-30-120000__manual', 8, {
      kind: 'manual',
      reasons: ['manual'],
      label: 'before the migration',
    }),
  ],
  expiring: [],
  total_bytes: 78_643_200,
  count: 3,
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <BackupsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('BackupsPage', () => {
  let posted: Array<{ url: string; body: unknown }>

  beforeEach(() => {
    posted = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === 'POST') {
          posted.push({ url, body: JSON.parse(String(init.body)) })
          return Response.json({
            restored: { files: 736 },
            safety: { name: '2609-07-152000__manual' },
            state: STATE,
          })
        }
        return Response.json(STATE)
      }),
    )
  })
  afterEach(() => vi.unstubAllGlobals())

  it('names every rung, and says which ones nothing has reached yet', async () => {
    renderPage()
    await screen.findByRole('group', { name: '2609-07-151833__auto' })

    // All six ages the operator asked for are listed, filled or not.
    for (const rung of ['a day', '3 days', 'a week', '2 weeks', 'a month', '3 months']) {
      expect(screen.getAllByText(rung).length).toBeGreaterThan(0)
    }
    // Two rungs are filled; the other four must say so out loud. The manual
    // archive fills none of them — a bookmark is not a restore point at an age.
    expect(screen.getAllByText('no backup this old yet')).toHaveLength(4)
  })

  it('restore needs the archive name typed, not just a click', async () => {
    renderPage()
    const row = await screen.findByRole('group', { name: '2609-07-151833__auto' })

    fireEvent.click(within(row).getByRole('button', { name: /Restore$/ }))
    const confirm = await screen.findByRole('button', { name: /Restore this backup/ })
    expect(confirm).toBeDisabled()

    const field = screen.getByLabelText('Type the backup name to confirm')
    fireEvent.change(field, { target: { value: '2609-07-151833__aut' } })
    expect(confirm).toBeDisabled()

    fireEvent.change(field, { target: { value: '2609-07-151833__auto' } })
    expect(confirm).toBeEnabled()
    fireEvent.click(confirm)

    await waitFor(() => expect(posted).toHaveLength(1))
    expect(posted[0].url).toBe('/api/backup/2609-07-151833__auto/restore')
    expect(posted[0].body).toEqual({ confirm: '2609-07-151833__auto' })
  })

  it('a pinned backup cannot be deleted by accident', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          archives: [archive('2609-07-151833__manual', 0, {
            kind: 'manual', pinned: true, reasons: ['pinned'],
          })],
        }),
      ),
    )
    renderPage()
    const row = await screen.findByRole('group', { name: '2609-07-151833__manual' })
    expect(within(row).getByRole('button', { name: /Delete/ })).toBeDisabled()
    expect(within(row).getByRole('button', { name: /Unpin/ })).toBeEnabled()
  })

  it('says the path was copied only when the browser allowed it', async () => {
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => init?.method === 'POST'
      ? Response.json({ opened: false, path: '/data/00-agents-backups', detail: 'No file manager here' })
      : Response.json(STATE)))
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn(async () => { throw new Error('denied') }) } })
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /Show in folder/ }))
    await waitFor(() => expect(said).toHaveBeenCalled())
    expect(said.mock.calls[0]![0]).toBe('No file manager here.')
  })

  it('shows count, size, and path for former backup folders and refuses rejected places clearly', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          backup_root: '/invented/data',
          root_source: 'SP_BACKUP_ROOT',
          root_error: 'the data root (/invented/data) is inside the backup root — refusing',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [{ path: '/invented/prior-archive-folder', count: 2, bytes: 3_145_728 }],
        }),
      ),
    )
    renderPage()
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('Data backups cannot use /invented/data')
    expect(alert.textContent).toContain('is inside the backup root')
    expect(screen.queryByText(/Archives are written to/)).toBeNull()
    expect(screen.queryByText(/saved beside it/)).toBeNull()
    expect(screen.getByText(/Copies of the data folder as \.tar\.gz files\./)).toBeTruthy()
    expect(screen.getByText('automatic backups paused until the folder is fixed')).toBeTruthy()

    const former = document.querySelector('[data-former-backups]')!
    expect(former.textContent).toBe('2 backups (3.0 MB) remain in the previous folder /invented/prior-archive-folder.')

    const empty = document.querySelector('[data-empty-archives]')!
    expect(empty.textContent).toBe(
      'Cannot read or write backups in the current folder until its path is fixed. Earlier backups remain in the previous folder listed above.',
    )
    expect(screen.queryByText(/No backups yet\. Back up now/)).toBeNull()
  })

  it('derives the page tagline from the active server place source without claiming beside it for new installs', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          data_root: '/invented/new-data',
          backup_root: '/invented/new-data/backups',
          root_source: 'data folder',
          root_error: '',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [],
        }),
      ),
    )
    const r1 = renderPage()
    await screen.findByText(/\/invented\/new-data\/backups/)
    expect(screen.queryByText(/saved beside it/)).toBeNull()
    expect(screen.getByText(/saved inside it as \.tar\.gz files/)).toBeTruthy()
    expect(document.querySelector('[data-empty-archives]')!.textContent).toBe(
      'No backups yet. Back up now, or wait for the automatic backup.',
    )
    r1.unmount()

    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          backup_root: '/invented/custom-backups',
          root_source: 'setting',
          root_error: '',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [{ path: '/invented/old-backups', count: 1, bytes: 1_048_576 }],
        }),
      ),
    )
    const r2 = renderPage()
    await screen.findByText(/\/invented\/custom-backups/)
    expect(screen.queryByText(/saved beside it/)).toBeNull()
    expect(screen.getByText(/saved in the configured backup folder as \.tar\.gz files/)).toBeTruthy()
    expect(document.querySelector('[data-former-backups]')!.textContent).toBe(
      '1 backup (1.0 MB) remains in the previous folder /invented/old-backups.',
    )
    expect(document.querySelector('[data-empty-archives]')!.textContent).toBe(
      'No backups in the current folder yet. Earlier backups remain in the previous folder listed above. Back up now, or wait for the automatic backup.',
    )
    r2.unmount()

    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          backup_root: '/invented/data-backups',
          root_source: 'sibling',
          root_error: '',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [],
        }),
      ),
    )
    const r3 = renderPage()
    await screen.findByText(/\/invented\/data-backups/)
    expect(screen.getByText(/saved beside it as \.tar\.gz files/)).toBeTruthy()
    r3.unmount()
  })

  it('never advises waiting for automatic backups when automatic backups are off (with or without former folders)', async () => {
    const cases: Array<{ former: Array<{ path: string; count: number; bytes: number }>; expected: string }> = [
      {
        former: [],
        expected: 'No backups yet. Automatic backups are off; use Back up now to make one.',
      },
      {
        former: [{ path: '/invented/old-backups', count: 1, bytes: 1_048_576 }],
        expected: 'No backups in the current folder yet. Earlier backups remain in the previous folder listed above. Automatic backups are off; use Back up now to make one.',
      },
      {
        former: [
          { path: '/invented/old-a', count: 1, bytes: 1_048_576 },
          { path: '/invented/old-b', count: 2, bytes: 2_097_152 },
        ],
        expected: 'No backups in the current folder yet. Earlier backups remain in the previous folders listed above. Automatic backups are off; use Back up now to make one.',
      },
    ]
    for (const c of cases) {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () =>
          Response.json({
            ...STATE,
            enabled: false,
            backup_root: '/invented/empty-backups',
            root_source: 'setting',
            root_error: '',
            archives: [],
            count: 0,
            total_bytes: 0,
            former: c.former,
          }),
        ),
      )
      const view = renderPage()
      await screen.findByText('automatic backups are off')
      const empty = document.querySelector('[data-empty-archives]')!
      expect(empty.textContent).toBe(c.expected)
      expect(empty.textContent).not.toContain('wait for the automatic backup')
      view.unmount()
    }

    // Russian locale also uses the disabled-auto copy without advising to wait for an automatic backup.
    setLangForTests('ru')
    try {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () =>
          Response.json({
            ...STATE,
            enabled: false,
            backup_root: '/invented/empty-backups',
            root_source: 'setting',
            root_error: '',
            archives: [],
            count: 0,
            total_bytes: 0,
            former: [],
          }),
        ),
      )
      const ruView = renderPage()
      await screen.findByText('автоматические копии выключены')
      const emptyRu = document.querySelector('[data-empty-archives]')!
      expect(emptyRu.textContent).toBe(
        'Копий пока нет. Автоматические копии выключены — нажмите «Сделать копию сейчас», чтобы создать копию.',
      )
      expect(emptyRu.textContent).not.toContain('дождитесь автоматической')
      ruView.unmount()
    } finally {
      setLangForTests('en')
    }
  })

  it('keeps the refused-folder message ahead of disabled-auto copy when root_error is set', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          enabled: false,
          backup_root: '/invented/data-backups',
          root_source: 'sibling',
          root_error: 'existing backup folder /invented/data-backups is a symbolic link — refusing',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [],
        }),
      ),
    )
    renderPage()
    await screen.findByRole('alert')
    expect(document.querySelector('[data-empty-archives]')!.textContent).toBe(
      'Cannot read or write backups in the current folder until its path is fixed.',
    )
  })

  it('keeps the empty state free of former-folder claims when a folder is refused with no former backups', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({
          ...STATE,
          backup_root: '/invented/data-backups',
          root_source: 'sibling',
          root_error: 'existing backup folder /invented/data-backups is a symbolic link — refusing',
          archives: [],
          count: 0,
          total_bytes: 0,
          former: [],
        }),
      ),
    )
    renderPage()
    await screen.findByRole('alert')
    expect(screen.queryByText(/saved beside it/)).toBeNull()
    expect(document.querySelector('[data-empty-archives]')!.textContent).toBe(
      'Cannot read or write backups in the current folder until its path is fixed.',
    )
    expect(screen.queryByText(/No backups yet/)).toBeNull()
  })

  it('translates the busy-writer 409 restore refusal into Russian', async () => {
    await loadDictionaries()
    setLangForTests('ru')
    try {
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string, init?: RequestInit) => {
          if (init?.method === 'POST' && url.endsWith('/restore')) {
            return Response.json(
              { detail: 'Slightly Parallel is busy writing background data; try restoring again in a moment.' },
              { status: 409 },
            )
          }
          return Response.json({
            ...STATE,
            archives: [archive('2609-07-151833__auto', 0, { reasons: ['newest'] })],
          })
        }),
      )
      renderPage()
      const row = await screen.findByRole('group', { name: '2609-07-151833__auto' })
      fireEvent.click(within(row).getByRole('button', { name: /Восстановить$/ }))
      const field = await screen.findByLabelText('Введите имя копии для подтверждения')
      fireEvent.change(field, { target: { value: '2609-07-151833__auto' } })
      fireEvent.click(screen.getByRole('button', { name: /Восстановить эту копию/ }))
      await waitFor(() => expect(said.error).toHaveBeenCalled())
      expect(said.error).toHaveBeenCalledWith(
        'Slightly Parallel сейчас записывает фоновые данные. Попробуйте восстановить ещё раз через несколько секунд.',
      )
    } finally {
      setLangForTests('en')
    }
  })
})
