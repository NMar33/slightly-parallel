import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { GitBackupProjects, type MirrorRow, type MirrorState } from './GitBackupProjects'
import { DataBackupPlace, GitBackupPlace } from './StoredIn'

const MB = 1024 ** 2
type Copy = Omit<MirrorRow, 'members' | 'copied'> & { projects: string[] }
const copy = (projects: string[], more: Partial<Copy> = {}): Copy => ({
  projects, mirror: `/demo/records/git-backup/${projects[0].replace('demo-', '')}-0a1b2c3d.git`, exists: false,
  behind_seconds: null, error: '', branches: 0, bytes: 0, kept: [], ...more,
})

/** The server of these tests: the general setting and each project's own answer, as GET /api/mirror reads them. */
let general = false
let own: Record<string, boolean> = {}
let posts: Array<{ path: string; body: unknown }> = []
let extra: Partial<MirrorState> = {}
let gone: Array<{ project: string; folder: string }> = []
const member = (project: string) => ({ project, own: own[project] ?? null, on: own[project] ?? general })
/** demo-notes and demo-site are two projects on one repository: one copy, one row. */
const rows = (): MirrorRow[] => [
  copy(['demo-kitchen'], { exists: true, bytes: 400 * MB, behind_seconds: 600, branches: 39,
    kept: [{ ref: 'refs/kept/20261217-104000.1797504000/batch/gone', branch: 'batch/gone', days_left: 30, restore: 'git fetch …' }] }),
  copy(['demo-notes', 'demo-site']),
  copy(['demo-shop'], { exists: true, bytes: 100 * MB, behind_seconds: 2 * 3600 }),
].map(({ projects, ...rest }) => {
  const members = projects.map(member)
  return { ...rest, members, copied: members.some((m) => m.on) }
})
const state = (): MirrorState => ({
  enabled: general, every_minutes: 15, root: '/demo/records/git-backup', root_source: 'data folder', root_error: '', kept_days: 30, stale_seconds: 3600,
  total_bytes: 500 * MB, mirrors: rows(), former: [],
  missing_folders: gone.map((g) => ({ ...member(g.project), folder: g.folder })), ...extra,
})

beforeEach(() => {
  general = false; own = {}; posts = []; extra = {}; gone = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^https?:\/\/[^/]+/, '')
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body)) as { enabled: boolean | null }
      posts.push({ path, body })
      const project = decodeURIComponent(path.split('/').pop()!)
      if (body.enabled === null) delete own[project]
      else own[project] = body.enabled
    }
    return new Response(JSON.stringify(state()), { status: 200, headers: { 'content-type': 'application/json' } })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const draw = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <GitBackupPlace />
    <GitBackupProjects />
  </QueryClientProvider>,
)
const line = (project: string) => within(document.querySelector<HTMLElement>(`[data-project="${project}"]`)!)
/** The whole row of the copy a project is in: its size, age, folder and notes are said there once. */
const copyOf = (project: string) => document.querySelector(`[data-project="${project}"]`)!.closest('[data-copy]')!

describe('git backup by project', () => {
  it('shows each project as the general setting has it, with its copy\'s size and age and the sum', async () => {
    draw()
    await waitFor(() => expect(document.querySelector('[data-project="demo-kitchen"]')).toBeTruthy())
    // Off for all: every switch is off and says it follows the general one.
    for (const project of ['demo-kitchen', 'demo-notes', 'demo-site', 'demo-shop']) {
      expect(line(project).getByRole('switch')).toHaveAttribute('aria-checked', 'false')
      expect(document.querySelector(`[data-project="${project}"] [data-whose]`)!.getAttribute('data-whose')).toBe('general')
      expect(line(project).queryByRole('button', { name: /^Reset/ })).toBeNull()
    }
    expect(screen.getByText('The switch above is off for all; a project can be turned on here.')).toBeTruthy()
    const kitchen = copyOf('demo-kitchen').textContent!
    expect(kitchen).toContain('400 MB')
    expect(kitchen).toContain('copied 10 min ago')
    expect(kitchen).toContain('/demo/records/git-backup/kitchen-0a1b2c3d.git')
    expect(kitchen).toContain('kept versions of deleted or rebuilt branches: 1')
    expect(copyOf('demo-notes').textContent).toContain('One copy for these projects')
    expect(document.querySelector('[data-total]')!.textContent).toBe('All copies together: 500 MB')
    // Where the copies are kept, and by whose word: here nothing is on yet, and it is said all the same.
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).toBe(
      'The copies are kept in /demo/records/git-backup (default, inside the data folder)')
    expect(document.querySelector('[data-place] code')!.textContent).toBe('/demo/records/git-backup')
    const writeText = vi.fn(async () => undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    fireEvent.click(within(document.querySelector('[data-place]') as HTMLElement).getByRole('button', { name: 'Copy path' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('/demo/records/git-backup'))
    // A copy that exists for a project that is off is not "late": nothing is promised for it.
    expect(copyOf('demo-shop').querySelector('[data-late]')).toBeNull()
  })

  it('gives a project its own answer in either direction and takes it back with reset', async () => {
    draw()
    await waitFor(() => expect(document.querySelector('[data-project="demo-shop"]')).toBeTruthy())
    // Off for all, this one turned on: its own answer, and now its two-hour-old copy is late.
    fireEvent.click(line('demo-shop').getByRole('switch', { name: 'Git backup of demo-shop' }))
    await waitFor(() => expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'true'))
    expect(posts).toEqual([{ path: '/api/mirror/projects/demo-shop', body: { enabled: true } }])
    expect(document.querySelector('[data-project="demo-shop"] [data-whose]')!.getAttribute('data-whose')).toBe('own')
    expect(copyOf('demo-shop').querySelector('[data-late]')!.textContent).toBe('copied 2 h ago')
    expect(line('demo-kitchen').getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    // Reset: back to the general answer, with null.
    fireEvent.click(line('demo-shop').getByRole('button', { name: 'Reset demo-shop to the general setting' }))
    await waitFor(() => expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'false'))
    expect(posts[1]).toEqual({ path: '/api/mirror/projects/demo-shop', body: { enabled: null } })
    expect(line('demo-shop').queryByRole('button', { name: /^Reset/ })).toBeNull()
  })

  it('with the setting on for all, leaves one project out and keeps that answer', async () => {
    general = true
    draw()
    await waitFor(() => expect(document.querySelector('[data-project="demo-kitchen"]')).toBeTruthy())
    expect(screen.getByText('The switch above is on for all; a project can be left out here.')).toBeTruthy()
    for (const project of ['demo-kitchen', 'demo-notes', 'demo-site', 'demo-shop']) expect(line(project).getByRole('switch')).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(line('demo-kitchen').getByRole('switch'))
    await waitFor(() => expect(line('demo-kitchen').getByRole('switch')).toHaveAttribute('aria-checked', 'false'))
    expect(posts).toEqual([{ path: '/api/mirror/projects/demo-kitchen', body: { enabled: false } }])
    expect(document.querySelector('[data-project="demo-kitchen"] [data-whose]')!.getAttribute('data-whose')).toBe('own')
    expect(line('demo-notes').getByRole('switch')).toHaveAttribute('aria-checked', 'true')
  })

  it('shows two projects on one repository as one row of the copy, each with its own switch', async () => {
    draw()
    await waitFor(() => expect(document.querySelector('[data-project="demo-site"]')).toBeTruthy())
    // Three copies, four projects: the shared one is one row, its size and age said once.
    expect(document.querySelectorAll('[data-copy]')).toHaveLength(3)
    expect(document.querySelectorAll('[data-project]')).toHaveLength(4)
    expect(copyOf('demo-site')).toBe(copyOf('demo-notes'))
    expect(copyOf('demo-site').querySelectorAll('[data-size]')).toHaveLength(1)
    expect(copyOf('demo-site').querySelectorAll('[data-age]')).toHaveLength(1)
    expect(copyOf('demo-site').querySelector('[data-age]')!.textContent).toBe('no copy')
    // The second project of the repository is turned on: the post names it, not the first.
    fireEvent.click(line('demo-site').getByRole('switch', { name: 'Git backup of demo-site' }))
    await waitFor(() => expect(line('demo-site').getByRole('switch')).toHaveAttribute('aria-checked', 'true'))
    expect(posts).toEqual([{ path: '/api/mirror/projects/demo-site', body: { enabled: true } }])
    expect(document.querySelector('[data-project="demo-site"] [data-whose]')!.getAttribute('data-whose')).toBe('own')
    // The first stays off and as for all; the copy they share is now made.
    expect(line('demo-notes').getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    expect(document.querySelector('[data-project="demo-notes"] [data-whose]')!.getAttribute('data-whose')).toBe('general')
    expect(copyOf('demo-site').querySelector('[data-age]')!.textContent).toBe('no copy yet')
    // Its reset is its own too.
    fireEvent.click(line('demo-site').getByRole('button', { name: 'Reset demo-site to the general setting' }))
    await waitFor(() => expect(line('demo-site').getByRole('switch')).toHaveAttribute('aria-checked', 'false'))
    expect(posts[1]).toEqual({ path: '/api/mirror/projects/demo-site', body: { enabled: null } })
    expect(copyOf('demo-site').querySelector('[data-age]')!.textContent).toBe('no copy')
  })

  it('names a project whose only folder is gone and still takes its own answer, though no project has a repository', async () => {
    general = true
    extra = { mirrors: [], total_bytes: 0 }
    gone = [{ project: 'demo-shop', folder: '/demo/work/shop' }, { project: 'demo-attic', folder: '/demo/work/attic' }]
    own = { 'demo-attic': false }
    draw()
    const warning = await screen.findByRole('alert')
    expect(warning.textContent).toBe('The folder of demo-shop is not on the disk: /demo/work/shop')
    expect(screen.getAllByRole('alert')).toHaveLength(1)        // a project that is off is promised nothing
    expect(screen.queryByText('No connected project has a git repository.')).toBeNull()
    // Both have their switch; the one that is on can be left out, and the warning goes with it.
    expect(line('demo-attic').getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    fireEvent.click(line('demo-shop').getByRole('switch', { name: 'Git backup of demo-shop' }))
    await waitFor(() => expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'false'))
    expect(posts).toEqual([{ path: '/api/mirror/projects/demo-shop', body: { enabled: false } }])
    expect(screen.queryByRole('alert')).toBeNull()
    fireEvent.click(line('demo-shop').getByRole('button', { name: 'Reset demo-shop to the general setting' }))
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy())
    expect(posts[1]).toEqual({ path: '/api/mirror/projects/demo-shop', body: { enabled: null } })
  })

  it('reads the list again when another window saves the settings, and tells the others of a project\'s own answer', async () => {
    const listeners: Array<() => void> = []
    const told: string[] = []
    vi.stubGlobal('BroadcastChannel', class {
      constructor(public name: string) {}
      addEventListener(_: string, fn: () => void) { if (this.name === 'sp-settings') listeners.push(fn) }
      removeEventListener() {}
      postMessage() { told.push(this.name) }
      close() {}
    })
    draw()
    await waitFor(() => expect(document.querySelector('[data-project="demo-shop"]')).toBeTruthy())
    expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    // The other window turned the general switch on and saved.
    general = true
    expect(listeners).toHaveLength(1)
    listeners[0]()
    await waitFor(() => expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'true'))
    expect(screen.getByText('The switch above is on for all; a project can be left out here.')).toBeTruthy()
    expect(document.querySelector('[data-project="demo-shop"] [data-whose]')!.getAttribute('data-whose')).toBe('general')
    // This window leaves a project out: the other windows are told on the same channel, once the answer is saved.
    expect(told).toEqual([])
    fireEvent.click(line('demo-shop').getByRole('switch'))
    await waitFor(() => expect(line('demo-shop').getByRole('switch')).toHaveAttribute('aria-checked', 'false'))
    expect(told).toEqual(['sp-settings'])
  })

  it('says where the copies are kept and whose word that is, also when no project has a repository or the place cannot be used', async () => {
    extra = { mirrors: [], total_bytes: 0, root: '/demo/other-disk/copies', root_source: 'setting' }
    const first = draw()
    await waitFor(() => expect(document.querySelector('[data-place]')).toBeTruthy())
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).toBe('The copies are kept in /demo/other-disk/copies (the folder chosen above)')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).not.toContain('default')
    expect(within(document.querySelector('[data-place]') as HTMLElement).getByRole('button', { name: 'Copy path' })).toBeTruthy()
    expect(screen.getByText('No connected project has a git repository.')).toBeTruthy()
    first.unmount()
    extra = { root: '/demo/sandbox/copies', root_source: 'SP_MIRROR_ROOT' }
    const second = draw()
    await waitFor(() => expect(document.querySelector('[data-place]')).toBeTruthy())
    expect(document.querySelector('[data-place]')!.getAttribute('data-source')).toBe('variable')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).toBe(
      'The copies are kept in /demo/sandbox/copies (set by the variable SP_MIRROR_ROOT, which goes before the setting)')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).not.toContain('default')
    second.unmount()
    // A copy that has no allowed place says why, on its row; a folder that cannot be used at all says it once, by the folder.
    extra = { mirrors: rows().map((r, i) => (i === 0 ? { ...r, exists: false, refused: 'the mirror would be inside the repository it copies' } : r)) }
    const third = draw()
    await waitFor(() => expect(document.querySelector('[data-refused]')).toBeTruthy())
    expect(document.querySelectorAll('[data-refused]')).toHaveLength(1)
    expect(copyOf('demo-kitchen').querySelector('[data-refused]')!.textContent).toBe('No copy can be made here: the mirror would be inside the repository it copies')
    third.unmount()
    extra = { root: 'copies', root_source: 'SP_MIRROR_ROOT', root_error: 'the folder chosen for the git backup is not a full path: copies',
      mirrors: rows().map((r) => ({ ...r, exists: false, refused: 'the folder chosen for the git backup is not a full path: copies' })) }
    draw()
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('the folder chosen for the git backup is not a full path: copies')
    expect(document.querySelector('[data-refused]')).toBeNull()
    expect(within(document.querySelector('[data-place]') as HTMLElement).queryByRole('button', { name: 'Copy path' })).toBeNull()
  })

  it('shows the copy of an earlier source, kept and no longer written to', async () => {
    extra = { former: [{ source: '/demo/work/old-kitchen/.git', mirror: '/demo/records/git-backup/old-kitchen-9c8d7e6f.git', bytes: 50 * MB,
      kept: [{ ref: 'refs/kept/20261201-090000.1796115600/batch/gone', branch: 'batch/gone', days_left: 14, restore: 'git fetch …' }] }] }
    draw()
    await waitFor(() => expect(document.querySelector('[data-former]')).toBeTruthy())
    const former = document.querySelector('[data-former]')!.textContent!
    expect(former).toContain('Earlier source: /demo/work/old-kitchen/.git')
    expect(former).toContain('/demo/records/git-backup/old-kitchen-9c8d7e6f.git')
    expect(former).toContain('50 MB')
    expect(former).toContain('Nothing is copied into it any more; what it keeps stays its 30 days.')
    expect(document.querySelector('[data-former] [role="switch"]')).toBeNull()
  })

  it('shows where data backups live for sibling, default, setting, variable, refused, and unknown-source states', async () => {
    const drawBackupPlace = (payload: { backup_root: string; root_source?: string; root_error?: string }) => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(payload), {
        status: 200, headers: { 'content-type': 'application/json' },
      })))
      return render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <DataBackupPlace />
        </QueryClientProvider>,
      )
    }

    const r1 = drawBackupPlace({ backup_root: '/demo/data-backups', root_source: 'sibling', root_error: '' })
    await waitFor(() => expect(document.querySelector('[data-place]')).toBeTruthy())
    expect(document.querySelector('[data-place]')!.getAttribute('data-source')).toBe('sibling')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).toBe(
      'Data backups are kept in /demo/data-backups (the folder beside the data folder, where your backups already are)')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).not.toContain('default')
    expect(within(document.querySelector('[data-place]') as HTMLElement).getByRole('button', { name: 'Copy path' })).toBeTruthy()
    r1.unmount()

    const r2 = drawBackupPlace({ backup_root: '/demo/data/backups', root_source: 'data folder', root_error: '' })
    await waitFor(() => expect(document.querySelector('[data-place]')).toBeTruthy())
    expect(document.querySelector('[data-place]')!.getAttribute('data-source')).toBe('default')
    expect(document.querySelector('[data-place] [data-place-text]')!.textContent).toBe(
      'Data backups are kept in /demo/data/backups (default, inside the data folder)')
    const writeBackupPath = vi.fn(async () => undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: writeBackupPath } })
    fireEvent.click(within(document.querySelector('[data-place]') as HTMLElement).getByRole('button', { name: 'Copy path' }))
    await waitFor(() => expect(writeBackupPath).toHaveBeenCalledWith('/demo/data/backups'))
    r2.unmount()

    // Refused place (e.g. SP_BACKUP_ROOT equals data_root): must say "cannot use", NOT "kept in", and hide copy button.
    const r3 = drawBackupPlace({
      backup_root: '/demo/data', root_source: 'SP_BACKUP_ROOT',
      root_error: 'the data root (/demo/data) is inside the backup root — refusing',
    })
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('is inside the backup root')
    const placeEl = document.querySelector('[data-place="backup"]')!
    expect(placeEl.getAttribute('data-refused-place')).toBe('1')
    expect(placeEl.querySelector('[data-place-text]')!.textContent).toContain('Data backups cannot use /demo/data')
    expect(placeEl.querySelector('[data-place-text]')!.textContent).not.toContain('are kept in')
    expect(within(placeEl as HTMLElement).queryByRole('button', { name: 'Copy path' })).toBeNull()
    r3.unmount()

    // Refused sibling (e.g. broken symlink at data-backups): must NOT claim backups already exist there or offer copy.
    const rSibErr = drawBackupPlace({
      backup_root: '/demo/data-backups', root_source: 'sibling',
      root_error: 'existing backup folder /demo/data-backups is a symbolic link — refusing',
    })
    const sibAlert = await screen.findByRole('alert')
    expect(sibAlert.textContent).toContain('is a symbolic link')
    const sibEl = document.querySelector('[data-place="backup"]')!
    expect(sibEl.querySelector('[data-place-text]')!.textContent).toContain('Data backups cannot use /demo/data-backups (the folder beside the data folder)')
    expect(sibEl.querySelector('[data-place-text]')!.textContent).not.toContain('where your backups already are')
    expect(within(sibEl as HTMLElement).queryByRole('button', { name: 'Copy path' })).toBeNull()
    rSibErr.unmount()

    // Compatibility: absent or unknown root_source must not guess "default" or "inside the data folder".
    for (const missingSource of [undefined, 'future_source']) {
      const rCompat = drawBackupPlace({ backup_root: '/external/backups', root_source: missingSource, root_error: '' })
      await waitFor(() => expect(document.querySelector('[data-place="backup"]')).toBeTruthy())
      const el = document.querySelector('[data-place="backup"]')!
      expect(el.getAttribute('data-source')).toBe('')
      expect(el.querySelector('[data-place-text]')!.textContent).toBe('Data backups are kept in /external/backups')
      expect(el.querySelector('[data-place-text]')!.textContent).not.toContain('default')
      expect(el.querySelector('[data-place-text]')!.textContent).not.toContain('inside the data folder')
      rCompat.unmount()
    }
  })

  it('keeps Copy path uncopied when the active folder changes while an earlier copy is still pending', async () => {
    for (const kind of ['mirror', 'backup'] as const) {
      let current = kind === 'mirror'
        ? { root: 'C:\\demo\\first-place', root_source: 'setting', root_error: '' }
        : { backup_root: 'C:\\demo\\first-place', root_source: 'setting', root_error: '' }
      vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(current), {
        status: 200, headers: { 'content-type': 'application/json' },
      })))
      let finishA!: () => void
      const writeText = vi.fn(() => new Promise<void>((resolve) => { finishA = resolve }))
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const view = render(
        <QueryClientProvider client={qc}>
          {kind === 'mirror' ? <GitBackupPlace /> : <DataBackupPlace />}
        </QueryClientProvider>,
      )
      await waitFor(() => expect(document.querySelector(`[data-place="${kind}"] code`)?.textContent).toBe('C:\\demo\\first-place'))
      fireEvent.click(within(document.querySelector(`[data-place="${kind}"]`) as HTMLElement).getByRole('button', { name: 'Copy path' }))
      expect(writeText).toHaveBeenCalledWith('C:\\demo\\first-place')

      current = kind === 'mirror'
        ? { root: 'C:\\demo\\second-place', root_source: 'setting', root_error: '' }
        : { backup_root: 'C:\\demo\\second-place', root_source: 'setting', root_error: '' }
      await qc.invalidateQueries()
      await waitFor(() => expect(document.querySelector(`[data-place="${kind}"] code`)?.textContent).toBe('C:\\demo\\second-place'))

      finishA()
      await Promise.resolve()
      await Promise.resolve()

      const placeEl = document.querySelector(`[data-place="${kind}"]`) as HTMLElement
      expect(within(placeEl).getByRole('button', { name: 'Copy path' }).textContent).toBe('Copy path')
      expect(within(placeEl).queryByText('Copied')).toBeNull()
      view.unmount()
    }
  })
})
