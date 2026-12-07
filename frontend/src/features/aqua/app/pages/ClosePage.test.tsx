import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import type { AquaSession } from '../model'
import { ClosePage, type CloseWorld } from './ClosePage'
import { useCloseMany } from './useCloseMany'

const now = Date.now() / 1000
const row = (over: Partial<AquaSession> & { id: string }): AquaSession => ({
  kind: 'shell', label: over.id, project: 'harbor', cwd: '/h', command: '', agent_id: '', task_id: '',
  created: new Date((now - 3600) * 1000).toISOString(), backend: 'tmux', state: 'shell', program: 'bash', last_output: now - 600,
  ...over,
} as AquaSession)

/** A fake window: live rows, screens per terminal, close and sleep that act on the rows. */
function fake(rows: AquaSession[], screens: Record<string, string>, running: Set<string> = new Set()) {
  const live = new Map(rows.map((r) => [r.id, r]))
  const sent: string[] = []
  let clock = 0
  const deps = {
    close: async (id: string) => { sent.push(`close ${id}`); live.delete(id); return null },
    sleep: async (id: string) => { sent.push(`sleep ${id}`); const r = live.get(id); if (r) live.set(id, { ...r, asleep: true, state: 'asleep' }); return null },
    sessions: async () => [...live.values()],
    wait: async (ms: number) => { clock += ms },
    now: () => clock,
  }
  let reading = 0
  let most = 0
  const world = {
    sessions: deps.sessions, trusted: () => true,
    // The cursor at the end of the line; the shell idle unless a command runs under it.
    inputLine: async (id: string) => {
      most = Math.max(most, ++reading)
      await new Promise((r) => setTimeout(r, 1))
      reading--
      const line = screens[id]
      return line == null ? null : { readable: true, line, x: line.length, idle_shell: !running.has(id) }
    },
  }
  return { deps, world, sent, live, most: () => most }
}

/** The page as the window mounts it: the run's state in a hook above the page. */
function Window({ rows, f, trusted, open = true, restoring }: { rows: AquaSession[]; f: ReturnType<typeof fake>; trusted?: () => boolean; open?: boolean; restoring?: ReadonlySet<string> }) {
  const many = useCloseMany(f.deps)
  const world: CloseWorld = { ...f.world, many, trusted: trusted ?? f.world.trusted, restoring }
  return open ? <ClosePage sessions={rows} titleOf={(s) => s.label} ws="p:harbor" canSleep world={world}
    wsOf={(s) => ({ id: `p:${s.project}`, name: s.project })} /> : null
}

function mount(rows: AquaSession[], f: ReturnType<typeof fake>, trusted?: () => boolean, restoring?: ReadonlySet<string>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const ui = (open: boolean) => <QueryClientProvider client={qc}><Window rows={rows} f={f} trusted={trusted} open={open} restoring={restoring} /></QueryClientProvider>
  const r = render(ui(true))
  return { hide: () => r.rerender(ui(false)), show: () => r.rerender(ui(true)) }
}

const order = () => [...document.querySelectorAll('tr[data-close]')].map((x) => x.getAttribute('data-close'))
const box = (id: string) => within(document.querySelector(`tr[data-close="${id}"]`) as HTMLElement).getByRole('checkbox') as HTMLInputElement
const result = (id: string) => document.querySelector(`tr[data-close="${id}"] [data-result]`)

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    if (String(url) === '/api/terminal/limit') {
      return Promise.resolve(new Response(JSON.stringify({
        count: 1, limit: 0, maximum: 256, memory: { total: null, available: null, used: 0, kinds: {} },
        sessions: [{ id: 'vim', label: 'vim', project: 'harbor', agent_id: '', agent_kind: 'shell', created: '', last_activity: now - 60, last_opened: now - 60,
          attached: false, running: true, recent_output: false, activity: 0, memory_bytes: 52_000_000 }],
      }), { status: 200, headers: { 'content-type': 'application/json' } }))
    }
    return Promise.resolve(new Response('{}', { status: 404 }))
  }))
})
afterEach(() => vi.unstubAllGlobals())

const ROWS = [
  row({ id: 'vim', state: 'running', program: 'vim' }),
  row({ id: 'typed' }),
  row({ id: 'nap', state: 'asleep', asleep: true, agent_id: 'cc-1', program: '' }),
  row({ id: 'gone', state: 'ended', program: '' }),
  row({ id: 'bare', agent_id: 'cc-2' }),
  row({ id: 'chat', state: 'waiting', program: 'claude', agent_id: 'cc-3', last_output: now - 30 }),
  row({ id: 'other', project: 'kelp' }),
]
const SCREENS = { typed: 'nick@box:~$ rm -rf build', bare: 'nick@box:~$ ', other: '$' }

describe('the «Close unneeded» page (tk_62ac0568)', () => {
  it('lists this workspace\'s terminals, the most unneeded first, with what each is and why; ticks only the empty and the ended ones', async () => {
    mount(ROWS, fake(ROWS, SCREENS))
    await waitFor(() => expect(order()).toEqual(['bare', 'gone', 'nap', 'typed', 'vim', 'chat']))
    const reason = (id: string) => document.querySelector(`tr[data-close="${id}"] [data-reason]`)!.textContent
    expect(reason('bare')).toBe('empty shell')
    expect(reason('gone')).toBe('ended')
    expect(reason('nap')).toBe('asleep: resumable')
    expect(reason('typed')).toBe('something is typed')
    expect(reason('vim')).toBe('vim running')
    expect(within(document.querySelector('tr[data-close="chat"]') as HTMLElement).getByText('agent Claude Code')).toBeTruthy()
    // The limit panel's memory, where it has it.
    expect(within(document.querySelector('tr[data-close="vim"]') as HTMLElement).getByText('52 MB')).toBeTruthy()
    // The ones in use carry a warning.
    expect(document.querySelector('tr[data-close="vim"] [data-warn]')).toBeTruthy()
    expect(document.querySelector('tr[data-close="bare"] [data-warn]')).toBeNull()
    await waitFor(() => expect(box('bare').checked).toBe(true))
    expect(box('gone').checked).toBe(true)
    for (const id of ['nap', 'typed', 'vim', 'chat']) expect(box(id).checked).toBe(false)
    expect(screen.getByRole('button', { name: /Close selected \(2\)/ })).toBeTruthy()
  })

  it('all workspaces and the search filter the rows; «Clear» and «Select all shown» (the empty and ended ones only)', async () => {
    mount(ROWS, fake(ROWS, SCREENS))
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.change(screen.getByRole('combobox', { name: 'Show' }), { target: { value: 'all' } })
    await waitFor(() => expect(order()).toContain('other'))
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(box('bare').checked).toBe(false)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search the terminals' }), { target: { value: 'kelp' } })
    expect(order()).toEqual(['other'])
    fireEvent.click(screen.getByRole('button', { name: 'Select all shown' }))
    expect(screen.getByRole('button', { name: /Close selected \(1\)/ })).toBeTruthy()
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search the terminals' }), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Select all shown' }))
    expect(screen.getByRole('button', { name: /Close selected \(3\)/ })).toBeTruthy()
    expect(box('vim').checked).toBe(false)
  })

  it('one confirm lists the chosen ones with a warning on those in use; nothing is sent before it', async () => {
    const f = fake(ROWS, SCREENS)
    mount(ROWS, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(box('vim'))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(3\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 3 terminals' })
    expect([...dialog.querySelectorAll('[data-confirm]')].map((x) => x.getAttribute('data-confirm')).sort()).toEqual(['bare', 'gone', 'vim'])
    expect(dialog.querySelector('[data-confirm="vim"] [data-warn]')).toBeTruthy()
    expect(dialog.querySelector('[data-confirm="bare"] [data-warn]')).toBeNull()
    expect(f.sent).toEqual([])
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(f.sent).toEqual([])
  })

  it('re-checks each before acting: one that became busy since the confirm is skipped; the others show the result read back', async () => {
    const screens: Record<string, string> = { ...SCREENS }
    const f = fake(ROWS, screens)
    mount(ROWS, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(2\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 2 terminals' })
    // After the confirm opened, someone typed in «bare».
    screens.bare = 'nick@box:~$ make deploy'
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close 2 terminals' }))
    await waitFor(() => expect(result('gone')?.getAttribute('data-result')).toBe('closed'))
    expect(result('bare')?.getAttribute('data-result')).toBe('skipped')
    expect(result('bare')?.textContent).toBe('skipped: now in use')
    expect(f.sent).toEqual(['close gone'])
    expect(box('bare').checked).toBe(true)
  })

  it('puts the chosen agent tabs to sleep and reports «asleep» once the list says so', async () => {
    const f = fake(ROWS, SCREENS)
    mount(ROWS, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(box('gone'))
    fireEvent.click(box('chat'))
    // «bare» (an agent link at its shell) and «chat» are agent tabs.
    fireEvent.click(screen.getByRole('button', { name: /Put to sleep selected \(2\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Put 2 chats to sleep' })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Put 2 chats to sleep' }))
    await waitFor(() => expect(result('chat')?.getAttribute('data-result')).toBe('asleep'))
    expect(result('bare')?.getAttribute('data-result')).toBe('asleep')
    expect(f.sent.sort()).toEqual(['sleep bare', 'sleep chat'])
  })

  it('the confirm acts only on a real click', async () => {
    const f = fake(ROWS, SCREENS)
    mount(ROWS, f, () => false)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(2\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 2 terminals' })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close 2 terminals' }))
    await new Promise((r) => setTimeout(r, 20))
    expect(f.sent).toEqual([])
  })

  it('the run goes on while the tab is closed; opened again, the tab shows the results', async () => {
    const f = fake(ROWS, SCREENS)
    const page = mount(ROWS, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(2\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 2 terminals' })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close 2 terminals' }))
    page.hide()
    await waitFor(() => expect(f.sent).toEqual(['close bare', 'close gone']))
    page.show()
    await waitFor(() => expect(result('gone')?.getAttribute('data-result')).toBe('closed'))
    expect(result('bare')?.getAttribute('data-result')).toBe('closed')
    // Not ticked again by default on reopening.
    expect(box('bare').checked).toBe(false)
  })

  it('a) a shell running a script is not ticked, whatever its last line ends with; b) a server tab at a prompt neither', async () => {
    const rows = [row({ id: 'script' }), row({ id: 'web', role: 'server' }), row({ id: 'bare' })]
    const f = fake(rows, { script: 'build 45%', web: 'nick@box:~$ ', bare: 'nick@box:~$ ' }, new Set(['script']))
    mount(rows, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    expect(box('script').checked).toBe(false)
    expect(box('web').checked).toBe(false)
    expect(document.querySelector('tr[data-close="script"]')!.getAttribute('data-tier')).toBe('busy')
    expect(document.querySelector('tr[data-close="script"] [data-reason]')!.textContent).toBe('a command is running')
    expect(document.querySelector('tr[data-close="web"]')!.getAttribute('data-tier')).toBe('busy')
  })

  it('a script started in an empty shell after the confirm: the re-check reads idle_shell afresh and skips it', async () => {
    const rows = [row({ id: 'bare' })]
    const running = new Set<string>()
    const f = fake(rows, { bare: 'nick@box:~$ ' }, running)
    mount(rows, f)
    await waitFor(() => expect(box('bare').checked).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(1\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 1 terminal' })
    running.add('bare')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close 1 terminal' }))
    await waitFor(() => expect(result('bare')?.textContent).toBe('skipped: now in use'))
    expect(f.sent).toEqual([])
  })

  it('while the restore offer holds an ended tab it is not ticked, and the confirm says closing drops it from the offer', async () => {
    const f = fake(ROWS, SCREENS)
    mount(ROWS, f, undefined, new Set(['gone']))
    await waitFor(() => expect(box('bare').checked).toBe(true))
    expect(box('gone').checked).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Select all shown' }))
    expect(box('gone').checked).toBe(false)
    fireEvent.click(box('gone'))
    fireEvent.click(screen.getByRole('button', { name: /Close selected \(2\)/ }))
    const dialog = await screen.findByRole('dialog', { name: 'Close 2 terminals' })
    expect(dialog.querySelector('[data-restore-note]')).toBeTruthy()
  })

  it('reads the input lines at most four at a time', async () => {
    const rows = Array.from({ length: 10 }, (_, i) => row({ id: `s${i}` }))
    const f = fake(rows, Object.fromEntries(rows.map((r) => [r.id, '$ '])))
    mount(rows, f)
    await waitFor(() => expect(box('s9').checked).toBe(true))
    expect(f.most()).toBeLessThanOrEqual(4)
    expect(f.most()).toBeGreaterThan(1)
  })
})
