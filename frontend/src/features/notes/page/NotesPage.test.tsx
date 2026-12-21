import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { HIDE_KEY, BY_KEY } from '../render/state'
import { hashOf } from '../render/model'
import type { NoteComment } from '../render/env'
import { toNote, type Feed, type WireNote } from './data'
import { NoteRead } from '../render/reader'
import { ServerNoteEnv } from './ServerEnv'
import { NotesPage } from './NotesPage'
import { TaskNotesSection } from './TaskNotesSection'

/** Invented notes of an invented project, as the server's feed sends them. */
const PLAN: WireNote = {
  id: 'nt_0a1b2c3d', project: 'harbor-app', kind: 'actions', title: 'Release steps', task: 'tk_11112222', entrypoint: '',
  chat: 'cc-aaaa0001', agent_id: 'cc-aaaa0001', created: '2026-11-16T09:00:00', updated: '2026-11-16T10:00:00', versions: 2,
  archived_at: '', replaces: [], replaced_by: '', words: 40,
  body: '# Release steps\n\nWhat is left before the release of tk_11112222.\n\n## By hand\n\n- [ ] Rotate the signing key\n- [ ] Upload the build\n\n## Pick one\n\n```choice Which icon?\n1. The wave\n2. The moon\n```\n',
  images: [],
}
const REVIEW: WireNote = {
  ...PLAN, id: 'nt_4e5f6a7b', kind: 'review', title: 'Home page review', task: '', versions: 1, updated: '2026-11-15T10:00:00',
  body: '# Home page review\n\nTwo layouts.\n\n```gallery\n![The wide layout](ni_00112233aa)\n```\n',
  images: [{ id: 'ni_00112233aa', caption: 'The wide layout', width: 1440, height: 900, src: '/api/notes/images/ni_00112233aa/file' }],
}
const FEED: Feed = {
  notes: [PLAN, REVIEW], marks: { ticks: {}, answers: {}, copied: {} },
  entities: { tk_11112222: { title: 'Ship the harbor app', status: 'doing', project: 'harbor-app' } }, projects: ['harbor-app'],
}

let posts: Array<{ url: string; body: Record<string, unknown> }> = []
function serve(feed: Feed, options: { failFirstComment?: boolean; versions?: Record<string, Partial<WireNote>> } = {}) {
  posts = []
  const comments = [...(feed.comments ?? [])]
  let failComment = options.failFirstComment
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })
    if (url.endsWith('/visible')) return new Response(null, { status: 204 })
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body))
      posts.push({ url, body })
      if (url.endsWith('/comments')) {
        if (failComment) {
          failComment = false
          return new Response(JSON.stringify({ detail: 'Connection interrupted' }), { status: 503 })
        }
        const comment: NoteComment = {
          id: `nc_${comments.length}`, note_id: PLAN.id, item: body.item, text: body.text,
          section: body.section ?? '', label: '', version: PLAN.versions, at: '2026-11-16T10:05:00',
        }
        comments.push(comment)
        return json({ comment })
      }
      return json({ ok: true })
    }
    const version = url.match(/^\/api\/notes\/([^/]+)\/full\?v=(\d+)$/)
    if (version) {
      const note = feed.notes.find((n) => n.id === version[1])
      const older = options.versions?.[`${version[1]}#${version[2]}`]
      if (note && older) return json({ ...note, ...older, version: Number(version[2]) })
    }
    if (url.startsWith('/api/notes/feed')) {
      const task = new URL(url, 'http://x').searchParams.get('task')
      const notes = task ? feed.notes.filter((n) => n.task === task || n.body.includes(task)) : feed.notes
      return json({ ...feed, notes, comments: comments.filter((c) => notes.some((n) => n.id === c.note_id)) })
    }
    return new Response('{}', { status: 404 })
  }))
}

function wrap(ui: ReactNode, url = '/notes') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}><MemoryRouter initialEntries={[url]}>{ui}</MemoryRouter></QueryClientProvider>
}

const media = window.matchMedia
beforeEach(() => {
  window.matchMedia = ((query: string) => ({
    matches: /min-width/.test(query), media: query, onchange: null,
    addEventListener: () => {}, removeEventListener: () => {}, addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
  })) as typeof window.matchMedia
  for (const k of [HIDE_KEY, BY_KEY]) localStorage.removeItem(k)
  serve(FEED)
})
afterEach(() => { window.matchMedia = media; vi.unstubAllGlobals() })

describe('the Notes page on the server\'s notes', () => {
  it('reads the notes whole, with live chips, and flips reading and tiles with one switch that stays in place', async () => {
    render(wrap(<NotesPage />))
    const feed = await screen.findByTestId('note-feed')
    expect(within(feed).getAllByText('Release steps').length).toBeGreaterThan(0)
    expect(document.querySelector('[data-chip="tk_11112222"]')?.textContent).toContain('Ship the harbor app')
    const sw = screen.getByTestId('view-switch')
    const toolbar = screen.getByTestId('toolbar')
    expect(toolbar.firstElementChild).toBe(sw)
    expect(within(sw).getByRole('button', { name: /Reading/ }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.queryByText('Back to reading')).toBeNull()
    expect(document.querySelector('[data-testid="zoom-out"]')).toBeNull()
    fireEvent.click(within(sw).getByRole('button', { name: /Tiles/ }))
    await waitFor(() => expect(document.querySelectorAll('[data-testid="note-tile"]')).toHaveLength(2))
    const sw2 = screen.getByTestId('view-switch')
    expect(screen.getByTestId('toolbar').firstElementChild).toBe(sw2)
    expect(within(sw2).getByRole('button', { name: /Tiles/ }).getAttribute('aria-pressed')).toBe('true')
    // The note that waits on an answer stands on the first shelf.
    expect(screen.getByRole('region', { name: 'answer' })).toBeTruthy()
    fireEvent.click(within(sw2).getByRole('button', { name: /Reading/ }))
    await screen.findByTestId('note-feed')
  })

  it('sends a tick and an answer to the server, keyed by the item text', async () => {
    render(wrap(<NotesPage />))
    const box = await screen.findByRole('checkbox', { name: 'Rotate the signing key' })
    fireEvent.click(box)
    await waitFor(() => expect(posts).toHaveLength(1))
    // With the version the page shows: the server keeps the act as made on it, whatever an agent wrote since.
    expect(posts[0]).toEqual({ url: '/api/notes/nt_0a1b2c3d/marks', body: { item: `nt_0a1b2c3d:k:${hashOf('Rotate the signing key')}`, kind: 'tick', value: true, version: 2 } })
    expect((box as HTMLInputElement).checked).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: /The moon/ }))
    await waitFor(() => expect(posts).toHaveLength(2))
    expect(posts[1]!.body).toMatchObject({ kind: 'answer', value: 1, version: 2 })
  })

  it('reads an earlier version with the answers and ticks made on it, as the server sends them', async () => {
    const v1 = '# Release steps\n\n## By hand\n\n- [ ] Rotate the old key\n\n## Pick one\n\n```choice Which icon first?\n1. Go\n2. Stay\n```\n'
    const recorded = { ticks: { [`${PLAN.id}:k:${hashOf('Rotate the old key')}`]: true },
      answers: { [`${PLAN.id}:q:${hashOf('Which icon first?' + 'Go|Stay')}`]: 0 }, copied: {}, earlier: [] }
    const said: NoteComment = { id: 'nc_v1', note_id: PLAN.id, item: `${PLAN.id}:q:${hashOf('Which icon first?' + 'Go|Stay')}`,
      text: 'only in summer', at: '2026-11-16T09:20:00', version: 1, section: 'Pick one', label: 'Which icon first?' }
    serve(FEED, { versions: { [`${PLAN.id}#1`]: { body: v1, marks: recorded, comments: [said] } } })
    render(wrap(<NotesPage />))
    const article = await waitFor(() => {
      const found = document.querySelector(`article[data-note="${PLAN.id}"]`) as HTMLElement | null
      expect(found).not.toBeNull()
      return found!
    })
    fireEvent.click(within(within(article).getByRole('radiogroup', { name: 'Version' })).getByText('v1'))
    expect(await within(article).findByRole('button', { name: /Go/ })).toHaveAttribute('aria-pressed', 'true')
    expect(within(article).getByRole('checkbox', { name: 'Rotate the old key' })).toBeChecked()
    // The comment v1's question had, under it (/full?v=1 sends it on v1's own id).
    expect(within(article).getByRole('button', { name: 'Comment on: Which icon first?' })).toHaveTextContent('1 comment')
  })

  it('shows a note read on its own (the Control Center window) with the marks its /full sent', async () => {
    const alone: WireNote = { ...PLAN, marks: { ticks: {}, copied: {},
      answers: { [`${PLAN.id}:q:${hashOf('Which icon?' + 'The wave|The moon')}`]: 1 },
      earlier: [{ note_id: PLAN.id, item: `${PLAN.id}:q:00000002`, kind: 'answer', version: 1, section: 'Pick one', at: '2026-11-16T09:30:00',
        question: 'Which colour?', options: ['Sea green', 'Sand'], value: 0, answer: { number: 1, option: 'Sea green' } }] } }
    render(wrap(<ServerNoteEnv feed={undefined} extraNote={alone}><NoteRead note={toNote(alone)} size="mid" /></ServerNoteEnv>))
    expect(await screen.findByRole('button', { name: /The moon/ })).toHaveAttribute('aria-pressed', 'true')
    const box = document.querySelector('[data-block="earlier"]') as HTMLElement
    expect(within(box).getByText('Sea green')).toBeInTheDocument()
  })

  it('shows the answers left on an earlier version, as the feed sends them', async () => {
    serve({ ...FEED, marks: { ticks: {}, answers: {}, copied: {}, earlier: [
      { note_id: PLAN.id, item: `${PLAN.id}:q:00000001`, kind: 'answer', version: 1, section: 'Pick one', at: '2026-11-16T09:30:00',
        question: 'Which colour?', options: ['Sea green', 'Sand'], value: 1, answer: { number: 2, option: 'Sand' } },
    ] } })
    render(wrap(<NotesPage />))
    const box = await waitFor(() => {
      const found = document.querySelector(`[data-note="${PLAN.id}"] [data-block="earlier"]`) as HTMLElement | null
      expect(found).not.toBeNull()
      return found!
    })
    expect(within(box).getByText('Which colour?')).toBeInTheDocument()
    expect(within(box).getByText('Sand')).toBeInTheDocument()
  })

  it('keeps an item comment draft after a failed write and scopes replies to their section or note', async () => {
    const note = { ...PLAN, body: PLAN.body + '\n## Later\n\n- [ ] Rotate the signing key\n' }
    serve({ ...FEED, notes: [note] }, { failFirstComment: true })
    render(wrap(<NotesPage />, `/notes?note=${note.id}`))
    const section = await screen.findByRole('region', { name: 'By hand' })
    const item = within(section).getByRole('button', { name: 'Comment on: Rotate the signing key' })
    fireEvent.click(item)
    const editor = within(section).getByRole('textbox', { name: 'Comment' })
    expect(editor).toHaveFocus()
    fireEvent.change(editor, { target: { value: 'Before the release\n<a>waiting</a>' } })
    const send = within(section).getByRole('button', { name: 'Send comment' })
    fireEvent.click(send)
    expect(await within(section).findByRole('alert')).toHaveTextContent('Connection interrupted')
    expect(editor).toHaveValue('Before the release\n<a>waiting</a>')
    fireEvent.click(send)
    const saved = await within(section).findByText(/<a>waiting<\/a>/)
    expect(saved.querySelector('a')).toBeNull()
    expect(posts[1]).toEqual(posts[0])
    expect(posts[1].body).toMatchObject({
      item: `${note.id}:k:${hashOf('Rotate the signing key')}`, section: 'By hand',
    })
    await waitFor(() => expect(item).toHaveFocus())
    const later = screen.getByRole('region', { name: 'Later' })
    fireEvent.click(within(later).getByRole('button', { name: 'Comment on: Rotate the signing key' }))
    expect(within(later).queryByText(/waiting/)).toBeNull()
    fireEvent.click(within(later).getByRole('button', { name: 'Cancel' }))
    fireEvent.click(item)

    fireEvent.click(screen.getByRole('button', { name: 'Comment on the note' }))
    const field = screen.getByRole('textbox', { name: 'Comment' })
    fireEvent.change(field, { target: { value: 'Whole note feedback' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send comment' }))
    expect(await screen.findByText('Whole note feedback')).toBeTruthy()
    expect(posts[2].body).toMatchObject({ item: null, text: 'Whole note feedback' })
  })

  it('opens a fold with pending actions, draws a diagram, and copies a literal task ID', async () => {
    const body = [
      PLAN.body, ':::fold Shipping', '- [ ] Attach the drawing', ':::',
      '```mermaid', 'flowchart LR', 'A[Print drawing] --> B[Bundle plans]', '```',
      '```copy Reference', 'See tk_f1c70000.', '```',
    ].join('\n')
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    serve({ ...FEED, notes: [{ ...PLAN, body }] })
    const { container } = render(wrap(<NotesPage />))
    await screen.findByText('Shipping')
    expect(container.querySelector<HTMLDetailsElement>('[data-block="fold"]')?.open).toBe(true)
    expect(screen.getByText('1 open')).toBeTruthy()
    expect(screen.getByText('Print drawing')).toBeTruthy()
    expect(container.querySelectorAll('[data-block="mermaid"] path[marker-end]')).toHaveLength(1)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Copy/ })) })
    expect(writeText).toHaveBeenCalledWith('See tk_f1c70000.')
  })

  it('draws a note\'s pictures from the server by id', async () => {
    render(wrap(<NotesPage />, '/notes?note=nt_4e5f6a7b'))
    await waitFor(() => expect(document.querySelector('img[src="/api/notes/images/ni_00112233aa/file"]')).toBeTruthy())
  })

  it('opens a gallery picture large, steps through the series with the keys and the buttons, shows it at its own size, and closes', async () => {
    const two: WireNote = {
      ...REVIEW, id: 'nt_5a5a5a5a', title: 'Two sheets',
      body: '# Two sheets\n\n```gallery\n![Sheet one](ni_aaaaaaaaaa)\n![Sheet two](ni_bbbbbbbbbb)\n```\n',
      images: [
        { id: 'ni_aaaaaaaaaa', caption: 'Sheet one', width: 3120, height: 3000, src: '/api/notes/images/ni_aaaaaaaaaa/file' },
        { id: 'ni_bbbbbbbbbb', caption: 'Sheet two', width: 3120, height: 3000, src: '/api/notes/images/ni_bbbbbbbbbb/file' },
      ],
    }
    serve({ ...FEED, notes: [two] })
    render(wrap(<NotesPage />, '/notes?note=nt_5a5a5a5a'))
    const open = (await screen.findAllByRole('button', { name: 'Open the picture large' }))[0]
    fireEvent.click(open)
    const dialog = await screen.findByRole('dialog', { name: 'Sheet one' })
    expect(within(dialog).getByText('1 / 2')).toBeTruthy()
    fireEvent.keyDown(window, { key: 'ArrowRight' })
    expect(await screen.findByRole('dialog', { name: 'Sheet two' })).toBeTruthy()
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Previous picture' }))
    const back = await screen.findByRole('dialog', { name: 'Sheet one' })
    const img = within(back).getByRole('img', { name: 'Sheet one' })
    expect(img.className).toContain('cursor-zoom-in')
    fireEvent.click(img)
    expect(within(back).getByRole('img', { name: 'Sheet one' }).className).toContain('max-w-none')
    expect(screen.getByRole('dialog')).toBeTruthy()
    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it('says how notes get written when there are none', async () => {
    serve({ ...FEED, notes: [] })
    render(wrap(<NotesPage />))
    expect(await screen.findByText('No notes yet.')).toBeTruthy()
    expect(screen.getByText(/It calls the Slightly Parallel tool note_write/)).toBeTruthy()
  })

  it('keeps the hash the server keys marks by', () => {
    // The same vectors as the backend's test_notes.py.
    expect(hashOf('hello')).toBe('4f9f2cab')
    expect(hashOf('Привет 👋')).toBe('eb9ef6cd')
  })

  it('shows honest delivery states under answered blocks in plain words', async () => {
    const choiceId = `nt_0a1b2c3d:q:${hashOf('Which icon?The wave|The moon')}`
    const states: Array<['pending' | 'sent' | 'received' | 'read', RegExp]> = [
      ['pending', /Summary for cc-\d+ 10 seconds after leaving the note, within 7 minutes/],
      ['sent', /Sent to cc-11111111, 14:01/],
      ['received', /cc-11111111 received, 14:01/],
      ['read', /cc-11111111 read, 14:02/],
    ]
    for (const [state, pattern] of states) {
      cleanup()
      serve({
        ...FEED,
        marks: { ...FEED.marks, answers: { [choiceId]: 0 } },
        delivery: {
          nt_0a1b2c3d: {
            subscribers: ['cc-11111111'],
            items: {
              [choiceId]: [{
                chat: 'cc-11111111',
                state,
                at: state === 'read' ? '2026-12-18T14:02:00' : '2026-12-18T14:01:00',
                msg_id: state === 'pending' ? '' : 'msg_aabbccdd',
              }],
            },
          },
        },
      })
      render(wrap(<NotesPage />, '/notes?note=nt_0a1b2c3d'))
      expect(await screen.findByText(pattern)).toBeTruthy()
      expect(screen.queryByText(/The agent reads the answer at its next turn/)).toBeNull()
    }
  })

  it('keeps showing delivery status after cancelling a previously answered choice', async () => {
    const choiceId = `nt_0a1b2c3d:q:${hashOf('Which icon?The wave|The moon')}`
    serve({
      ...FEED,
      marks: { ticks: {}, answers: {}, copied: {} },
      delivery: {
        nt_0a1b2c3d: {
          subscribers: ['cc-11111111'],
          items: {
            [choiceId]: [{
              chat: 'cc-11111111',
              state: 'pending',
              at: '2026-12-18T14:03:00',
              msg_id: '',
            }],
          },
        },
      },
    })
    render(wrap(<NotesPage />, '/notes?note=nt_0a1b2c3d'))
    expect(await screen.findByText(/Summary for cc-\d+ 10 seconds after leaving the note, within 7 minutes/)).toBeTruthy()
    expect(screen.getByText('your answer is needed')).toBeTruthy()
  })

  it('does not paint current-version delivery status onto an earlier version', async () => {
    const choiceId = `nt_0a1b2c3d:q:${hashOf('Which icon?The wave|The moon')}`
    const tickId = `nt_0a1b2c3d:k:${hashOf('Rotate the signing key')}`
    serve(
      {
        ...FEED,
        marks: { ticks: { [tickId]: true }, answers: { [choiceId]: 1 }, copied: {} },
        delivery: {
          nt_0a1b2c3d: {
            subscribers: ['cc-11111111'],
            items: {
              [choiceId]: [{ chat: 'cc-11111111', state: 'read', at: '2026-12-18T14:02:00', msg_id: 'msg_aabbccdd' }],
              [tickId]: [{ chat: 'cc-11111111', state: 'read', at: '2026-12-18T14:02:00', msg_id: 'msg_aabbccdd' }],
              __note__: [{ chat: 'cc-11111111', state: 'sent', at: '2026-12-18T14:01:00', msg_id: 'msg_aabbccdd' }],
            },
          },
        },
      },
      {
        versions: {
          'nt_0a1b2c3d#1': {
            body: PLAN.body,
            marks: { ticks: {}, answers: { [choiceId]: 0 }, copied: {} },
            comments: [],
            delivery: { subscribers: ['cc-11111111'], items: {} },
          },
        },
      },
    )
    render(wrap(<NotesPage />, '/notes?note=nt_0a1b2c3d'))
    const article = await waitFor(() => {
      const found = document.querySelector(`article[data-note="${PLAN.id}"]`) as HTMLElement | null
      expect(found).not.toBeNull()
      return found!
    })
    expect((await within(article).findAllByText(/cc-11111111 read, 14:02/)).length).toBeGreaterThan(0)
    expect(within(article).getByRole('button', { name: /The moon/ }).getAttribute('aria-pressed')).toBe('true')

    fireEvent.click(within(within(article).getByRole('radiogroup', { name: 'Version' })).getByText('v1'))
    await waitFor(() => {
      expect(within(article).getByRole('button', { name: /The wave/ }).getAttribute('aria-pressed')).toBe('true')
    })
    expect(within(article).queryByText(/cc-11111111 read, 14:02/)).toBeNull()
    expect(within(article).queryByText(/Sent to cc-11111111, 14:01/)).toBeNull()
    expect(article.querySelector('[data-delivery]')).toBeNull()
  })

  it('hides stale delivery receipts immediately while a delayed cancel or tick POST /marks is in flight', async () => {
    const choiceId = `nt_0a1b2c3d:q:${hashOf('Which icon?The wave|The moon')}`
    const tickId = `nt_0a1b2c3d:k:${hashOf('Rotate the signing key')}`
    let currentFeed: Feed = {
      ...FEED,
      marks: { ticks: { [tickId]: true }, answers: { [choiceId]: 1 }, copied: {} },
      delivery: {
        nt_0a1b2c3d: {
          subscribers: ['cc-11111111'],
          items: {
            [choiceId]: [{ chat: 'cc-11111111', state: 'read', at: '2026-12-18T14:02:00', msg_id: 'msg_aabbccdd' }],
            [tickId]: [{ chat: 'cc-11111111', state: 'read', at: '2026-12-18T14:02:00', msg_id: 'msg_aabbccdd' }],
          },
        },
      },
    }
    let releasePost: (() => void) | null = null
    let releaseRefetch: (() => void) | null = null
    let feedCalls = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })
      if (init?.method === 'POST' && url.endsWith('/marks')) {
        await new Promise<void>((resolve) => { releasePost = resolve })
        currentFeed = {
          ...FEED,
          marks: { ticks: { [tickId]: true }, answers: {}, copied: {} },
          delivery: {
            nt_0a1b2c3d: {
              subscribers: ['cc-11111111'],
              items: {
                [choiceId]: [{ chat: 'cc-11111111', state: 'pending', at: '2026-12-18T14:03:00', msg_id: '' }],
                [tickId]: [{ chat: 'cc-11111111', state: 'read', at: '2026-12-18T14:02:00', msg_id: 'msg_aabbccdd' }],
              },
            },
          },
        }
        return json({ ok: true })
      }
      if (url.startsWith('/api/notes/feed')) {
        feedCalls += 1
        if (feedCalls === 2) {
          await new Promise<void>((resolve) => { releaseRefetch = resolve })
        }
        return json(currentFeed)
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, '/notes?note=nt_0a1b2c3d'))
    const choiceBlock = await waitFor(() => {
      const el = document.querySelector('[data-block="choice"]') as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    expect(within(choiceBlock).getByText(/cc-11111111 read, 14:02/)).toBeTruthy()
    const moonBtn = within(choiceBlock).getByRole('button', { name: /The moon/ })
    expect(moonBtn.getAttribute('aria-pressed')).toBe('true')

    // Click The moon again to cancel while POST /marks is delayed:
    // selection clears and stale "read, 14:02" must vanish immediately.
    fireEvent.click(moonBtn)
    await waitFor(() => {
      expect(within(choiceBlock).getByRole('button', { name: /The moon/ }).getAttribute('aria-pressed')).toBe('false')
    })
    expect(within(choiceBlock).queryByText(/cc-11111111 read, 14:02/)).toBeNull()
    expect(choiceBlock.querySelector('[data-delivery]')).toBeNull()

    // Release POST /marks, keep the invalidated feed refetch pending:
    // stale "read, 14:02" must stay hidden until the fresh feed arrives.
    await act(async () => { releasePost?.() })
    await waitFor(() => expect(releaseRefetch).not.toBeNull())
    expect(within(choiceBlock).queryByText(/cc-11111111 read, 14:02/)).toBeNull()

    // Release the fresh feed: confirmed cancellation now shows pending.
    await act(async () => { releaseRefetch?.() })
    expect(await within(choiceBlock).findByText(/Summary for cc-\d+ 10 seconds after leaving the note, within 7 minutes/)).toBeTruthy()
  })

  it('keeps both per-call callbacks when two marks settle out of order (delivery restored and 409 reverted)', async () => {
    const choiceKey = `${PLAN.id}:q:${hashOf('Which icon?The wave|The moon')}`
    const tickKey = `${PLAN.id}:k:${hashOf('Rotate the signing key')}`
    let currentFeed: Feed = {
      ...FEED,
      marks: { ticks: { [tickKey]: true }, answers: { [choiceKey]: 1 }, copied: {} },
      delivery: {
        [PLAN.id]: {
          subscribers: ['demo-agent'],
          items: {
            [choiceKey]: [{ chat: 'demo-agent', state: 'read', at: '2026-11-16T14:02:00', msg_id: '' }],
          },
        },
      },
    }

    const resolvers = new Map<string, (res: Response) => void>()
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (init?.method === 'POST' && url.endsWith('/marks')) {
        const body = JSON.parse(String(init.body)) as { item: string; kind: string; value: unknown }
        return await new Promise<Response>((resolve) => {
          resolvers.set(body.kind, resolve)
        })
      }
      if (url.startsWith('/api/notes/feed')) {
        return json(currentFeed)
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, '/notes?note=nt_0a1b2c3d'))
    const choiceBlock = await waitFor(() => {
      const el = document.querySelector('[data-block="choice"]') as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    const moonBtn = within(choiceBlock).getByRole('button', { name: /The moon/ })
    const tickBox = screen.getByRole('checkbox', { name: 'Rotate the signing key' }) as HTMLInputElement
    expect(moonBtn.getAttribute('aria-pressed')).toBe('true')
    expect(tickBox.checked).toBe(true)

    // 1. Cancel choice A, immediately untick checkbox B while A is still pending.
    fireEvent.click(moonBtn)
    fireEvent.click(tickBox)
    await waitFor(() => expect(resolvers.has('answer') && resolvers.has('tick')).toBe(true))

    // 2. B responds 200 BEFORE A responds 409.
    currentFeed = {
      ...currentFeed,
      marks: { ...currentFeed.marks, ticks: { [tickKey]: false } },
    }
    await act(async () => {
      resolvers.get('tick')!(json({ ok: true }))
    })
    await act(async () => {
      resolvers.get('answer')!(json({ detail: 'Version conflict' }, 409))
    })

    // A's 409 callback must still run: selection restores to The moon and delivery line returns.
    await waitFor(() => {
      expect(within(choiceBlock).getByRole('button', { name: /The moon/ }).getAttribute('aria-pressed')).toBe('true')
    })
    expect(await within(choiceBlock).findByText(/demo-agent read, 14:02/)).toBeTruthy()
    expect(tickBox.checked).toBe(false)
  })

  it('opens a direct ?note= immediately via /full while /feed is still pending, then merges the feed without unmounting or losing a comment draft', async () => {
    const target: WireNote = {
      ...PLAN,
      id: 'nt_90000009',
      title: 'Target note deep in feed',
      updated: '2026-11-10T10:00:00',
      body: '# Target note deep in feed\n\n## Details\n\n- [ ] Check deployment\n',
      marks: { ticks: {}, answers: {}, copied: {} },
      comments: [],
    }
    const newerNotes: WireNote[] = Array.from({ length: 6 }, (_, i) => ({
      ...REVIEW,
      id: `nt_9000000${i}`,
      title: `Newer note ${i}`,
      updated: `2026-11-1${6 - i}T10:00:00`,
      body: `# Newer note ${i}\n\nSummary ${i}.\n`,
    }))
    let resolveFeed!: (res: Response) => void
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/notes/${target.id}/full`) return json(target)
      if (url.startsWith('/api/notes/feed')) {
        return await new Promise<Response>((resolve) => { resolveFeed = resolve })
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${target.id}`))
    // Target note renders immediately before /api/notes/feed responds.
    expect(await screen.findByRole('heading', { name: 'Target note deep in feed' })).toBeTruthy()
    expect(screen.queryByText('Newer note 0')).toBeNull()

    // Start typing a comment draft while the feed is still pending.
    fireEvent.click(screen.getByRole('button', { name: 'Comment on the note' }))
    const editor = screen.getByRole('textbox', { name: 'Comment' })
    fireEvent.change(editor, { target: { value: 'Draft kept across feed arrival' } })

    // Now the full feed arrives with 6 newer notes prepended before target (beyond PAGE=3).
    await act(async () => {
      resolveFeed(json({
        notes: [...newerNotes, target],
        marks: { ticks: {}, answers: {}, copied: {} },
        comments: [],
        entities: {},
        projects: ['harbor-app'],
      }))
    })

    // Full feed loaded AND target remained mounted with the operator's draft intact.
    const noteFeed = screen.getByTestId('note-feed')
    expect(await within(noteFeed).findByRole('heading', { name: 'Newer note 0' })).toBeTruthy()
    expect(screen.getByRole('textbox', { name: 'Comment' })).toHaveValue('Draft kept across feed arrival')
  })

  it('opens an archived note via direct ?note= even when the active feed omits it', async () => {
    const archivedNote: WireNote = {
      ...PLAN,
      id: 'nt_a0000001',
      title: 'Archived decision memo',
      archived_at: '2026-11-17T09:00:00',
      body: '# Archived decision memo\n\nStill readable by direct link.\n',
      marks: { ticks: {}, answers: {}, copied: {} },
      comments: [],
    }
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/notes/${archivedNote.id}/full`) return json(archivedNote)
      if (url.startsWith('/api/notes/feed')) return json(FEED)
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${archivedNote.id}`))
    expect(await screen.findByRole('heading', { name: 'Archived decision memo' })).toBeTruthy()
    expect(await screen.findByRole('heading', { name: 'Release steps' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Restore' })).toBeTruthy()
  })

  it('shows a not-found notice for a missing ?note= while still loading the feed', async () => {
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/notes/nt_missing1/full') return json({ detail: 'note nt_missing1 not found' }, 404)
      if (url.startsWith('/api/notes/feed')) return json(FEED)
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, '/notes?note=nt_missing1'))
    expect(await screen.findByText('nt_missing1: not found')).toBeTruthy()
    expect(await screen.findByRole('heading', { name: 'Release steps' })).toBeTruthy()
  })

  it('does not roll back a newer direct ?note= snapshot when an older feed arrives later', async () => {
    const choiceKey = `${PLAN.id}:q:${hashOf('Which icon?' + 'The wave|The moon')}`
    const fresherDirect: WireNote = {
      ...PLAN,
      versions: 3,
      updated: '2026-11-16T12:00:00',
      body: '# Release steps v3\n\n## Pick one\n\n```choice Which icon?\n1. The wave\n2. The moon\n```\n',
      // Choice was cleared in the newer direct snapshot (must not leak back from stale feed).
      marks: { ticks: {}, answers: {}, copied: {} },
      comments: [{
        id: 'nc_fresh1', note_id: PLAN.id, item: '', text: 'Fresh operator comment',
        section: '', label: '', version: 3, at: '2026-11-16T12:01:00',
      }],
    }
    const staleFeed: Feed = {
      ...FEED,
      notes: [PLAN, REVIEW],
      marks: { ticks: {}, answers: { [choiceKey]: 1 }, copied: {} },
      comments: [],
    }
    let resolveFeed!: (res: Response) => void
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/notes/${PLAN.id}/full`) return json(fresherDirect)
      if (url.startsWith('/api/notes/feed')) {
        return await new Promise<Response>((resolve) => { resolveFeed = resolve })
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    expect(await screen.findByRole('heading', { name: 'Release steps v3' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Comment on the note' }))
    expect(await screen.findByText('Fresh operator comment')).toBeTruthy()

    await act(async () => { resolveFeed(json(staleFeed)) })
    expect(await screen.findByRole('heading', { name: 'Home page review' })).toBeTruthy()
    // Newer direct note heading, comment, and cleared answer stayed intact.
    expect(screen.getByRole('heading', { name: 'Release steps v3' })).toBeTruthy()
    expect(screen.getByText('Fresh operator comment')).toBeTruthy()
    expect(screen.getByRole('button', { name: /The moon/ })).toHaveAttribute('aria-pressed', 'false')
  })

  it('keeps a directly opened ?note= readable when /api/notes/feed fails', async () => {
    const directNote: WireNote = { ...PLAN, marks: { ticks: {}, answers: {}, copied: {} }, comments: [] }
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/notes/${PLAN.id}/full`) return json(directNote)
      if (url.startsWith('/api/notes/feed')) return json({ detail: 'feed unavailable' }, 503)
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    expect(await screen.findByRole('heading', { name: 'Release steps' })).toBeTruthy()
    expect(await screen.findByText('Could not load the notes.')).toBeTruthy()
  })

  it('uses notes_revision so a stale feed with the same version and updated cannot restore a cleared choice', async () => {
    const choiceKey = `${PLAN.id}:q:${hashOf('Which icon?' + 'The wave|The moon')}`
    const directCleared: WireNote = {
      ...PLAN,
      notes_revision: '0:1700000000000000000:100:1700000000000000200:250:0',
      marks: { ticks: {}, answers: {}, copied: {} },
      comments: [],
    }
    const olderFeed: Feed = {
      ...FEED,
      notes: [PLAN, REVIEW],
      notes_revision: '0:1700000000000000000:100:1700000000000000100:200:0',
      marks: { ticks: {}, answers: { [choiceKey]: 1 }, copied: {} },
      comments: [],
    }
    let resolveFeed!: (res: Response) => void
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === `/api/notes/${PLAN.id}/full`) return json(directCleared)
      if (url.startsWith('/api/notes/feed')) {
        return await new Promise<Response>((resolve) => { resolveFeed = resolve })
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    expect(await screen.findByRole('button', { name: /The moon/ })).toHaveAttribute('aria-pressed', 'false')

    await act(async () => { resolveFeed(json(olderFeed)) })
    expect(await screen.findByRole('heading', { name: 'Home page review' })).toBeTruthy()
    expect(screen.getByRole('button', { name: /The moon/ })).toHaveAttribute('aria-pressed', 'false')
  })

  it('unlocks and clears the comment editor immediately after saving even while /api/notes/feed refetch is held', async () => {
    const directNote: WireNote = { ...PLAN, marks: { ticks: {}, answers: {}, copied: {} }, comments: [] }
    const savedComment: NoteComment = {
      id: 'nc_fast1', note_id: PLAN.id, item: '', text: 'Saved while feed pending',
      section: '', label: '', version: PLAN.versions, at: '2026-11-16T10:10:00',
    }
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (init?.method === 'POST' && url.endsWith('/comments')) {
        return json({ comment: savedComment })
      }
      if (url === `/api/notes/${PLAN.id}/full`) return json(directNote)
      if (url.startsWith('/api/notes/feed')) {
        return await new Promise<Response>(() => {})
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    expect(await screen.findByRole('heading', { name: 'Release steps' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Comment on the note' }))
    const editor = screen.getByRole('textbox', { name: 'Comment' })
    fireEvent.change(editor, { target: { value: 'Saved while feed pending' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send comment' }))

    expect(await screen.findByText('Saved while feed pending')).toBeTruthy()
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Comment' })).toHaveValue(''))
    expect(screen.getByRole('textbox', { name: 'Comment' })).not.toBeDisabled()
    expect(screen.getByRole('button', { name: 'Cancel' })).not.toBeDisabled()
  })

  it('enables Restore immediately after archiving a direct ?note= even while /api/notes/feed refetch is held', async () => {
    let archivedAt = ''
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (init?.method === 'POST' && url === `/api/notes/${PLAN.id}/archive`) {
        archivedAt = '2611-16'
        return json({ note: { id: PLAN.id, archived_at: archivedAt } })
      }
      if (url === `/api/notes/${PLAN.id}/full`) {
        return json({ ...PLAN, archived_at: archivedAt, marks: { ticks: {}, answers: {}, copied: {} }, comments: [] })
      }
      if (url.startsWith('/api/notes/feed')) {
        return await new Promise<Response>(() => {})
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    const article = await waitFor(() => {
      const el = document.querySelector(`article[data-note="${PLAN.id}"]`) as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    const archiveBtn = within(article).getByRole('button', { name: 'Archive' })
    fireEvent.click(archiveBtn)

    const restoreBtn = await within(article).findByRole('button', { name: 'Restore' })
    await waitFor(() => expect(restoreBtn).not.toBeDisabled())
  })

  it('switches Archive to enabled Restore immediately when the note is already in the feed cache and feed refetch is delayed', async () => {
    let feedCalls = 0
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (init?.method === 'POST' && url === `/api/notes/${PLAN.id}/archive`) {
        return json({ note: { id: PLAN.id, archived_at: '2611-16' } })
      }
      if (url.startsWith('/api/notes/feed')) {
        feedCalls += 1
        if (feedCalls === 1) return json(FEED)
        return await new Promise<Response>(() => {})
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    const article = await waitFor(() => {
      const el = document.querySelector(`article[data-note="${PLAN.id}"]`) as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    const archiveBtn = within(article).getByRole('button', { name: 'Archive' })
    fireEvent.click(archiveBtn)

    const restoreBtn = await within(article).findByRole('button', { name: 'Restore' })
    await waitFor(() => expect(restoreBtn).not.toBeDisabled())
  })

  it('keeps stale delivery receipts hidden after feed loads and disables direct query until post-mark feed refetch finishes', async () => {
    const choiceKey = `${PLAN.id}:q:${hashOf('Which icon?' + 'The wave|The moon')}`
    const initialDelivery = {
      [PLAN.id]: {
        subscribers: ['demo-agent'],
        items: { [choiceKey]: [{ chat: 'demo-agent', state: 'read' as const, at: '2026-11-16T14:02:00', msg_id: 'msg_demo0001' }] },
      },
    }
    const feedWithDelivery: Feed = {
      ...FEED,
      marks: { ticks: {}, answers: { [choiceKey]: 1 }, copied: {} },
      delivery: initialDelivery,
    }
    let feedCalls = 0
    let resolveSecondFeed!: (res: Response) => void
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (init?.method === 'POST' && url.endsWith('/marks')) {
        return json({ ok: true })
      }
      if (url === `/api/notes/${PLAN.id}/full`) {
        return json({
          ...PLAN,
          marks: { ticks: {}, answers: { [choiceKey]: 1 }, copied: {} },
          comments: [],
          delivery: initialDelivery[PLAN.id],
        })
      }
      if (url.startsWith('/api/notes/feed')) {
        feedCalls += 1
        if (feedCalls === 1) return json(feedWithDelivery)
        return await new Promise<Response>((resolve) => { resolveSecondFeed = resolve })
      }
      return new Response('{}', { status: 404 })
    }))

    render(wrap(<NotesPage />, `/notes?note=${PLAN.id}`))
    expect(await screen.findByRole('heading', { name: 'Home page review' })).toBeTruthy()
    expect(await screen.findByText(/demo-agent read, 14:02/)).toBeTruthy()

    // Now the direct query is cached but disabled; toggling choice must wait for the feed refetch before clearing dirtyDelivery.
    fireEvent.click(screen.getByRole('button', { name: /The wave/ }))
    await waitFor(() => expect(feedCalls).toBeGreaterThanOrEqual(2))
    expect(screen.queryByText(/demo-agent read, 14:02/)).toBeNull()

    await act(async () => {
      resolveSecondFeed(json({
        ...feedWithDelivery,
        marks: { ticks: {}, answers: { [choiceKey]: 0 }, copied: {} },
        delivery: {
          [PLAN.id]: {
            subscribers: ['demo-agent'],
            items: { [choiceKey]: [{ chat: 'demo-agent', state: 'pending' as const, at: '', msg_id: '' }] },
          },
        },
      }))
    })
    expect(await screen.findByText(/demo-agent/)).toBeTruthy()
  })
})

describe('a task\'s notes in its window', () => {
  it('lists the task\'s notes with what waits, and works in place', async () => {
    render(wrap(<TaskNotesSection taskId="tk_11112222" />))
    const section = await screen.findByTestId('task-notes')
    expect(within(section).getByText('Release steps')).toBeTruthy()
    expect(within(section).getByText('this task\'s note')).toBeTruthy()
    expect(within(section).getByRole('link', { name: 'Open on the Notes page' }).getAttribute('href')).toBe('/notes?note=nt_0a1b2c3d')
    await act(async () => { fireEvent.click(within(section).getByRole('button', { name: /The wave/ })) })
    await waitFor(() => expect(posts.at(-1)?.body).toMatchObject({ kind: 'answer', value: 0 }))
  })

  it('draws nothing for a task with no notes', async () => {
    const { container } = render(wrap(<TaskNotesSection taskId="tk_99998888" />))
    await waitFor(() => expect(fetch).toHaveBeenCalled())
    expect(container.querySelector('[data-testid="task-notes"]')).toBeNull()
  })
})
