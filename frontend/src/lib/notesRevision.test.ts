import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'

import { refreshChangedNotes } from './notesRevision'

/** An earlier version open in one window; the operator answers on it in another. */
describe('the notes revision poll', () => {
  it('reads an open earlier version again when the notes changed: its marks can', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let revision = 'r1'
    const read = vi.fn(async () => ({ id: 'nt_0a1b2c3d', version: 1, notes_revision: revision, marks: { answers: {} } }))
    const observer = new QueryObserver(client, { queryKey: ['notes', 'version', 'nt_0a1b2c3d', 1], queryFn: read, staleTime: Infinity })
    const stop = observer.subscribe(() => {})
    await vi.waitFor(() => expect(observer.getCurrentResult().data?.notes_revision).toBe('r1'))
    // The answer from the other window: the server's revision moves on.
    revision = 'r2'
    refreshChangedNotes(client, 'r2', Date.now() + 1)
    await vi.waitFor(() => expect(observer.getCurrentResult().data?.notes_revision).toBe('r2'))
    expect(read).toHaveBeenCalledTimes(2)
    // The same revision again: nothing to read.
    refreshChangedNotes(client, 'r2', Date.now() + 1)
    await new Promise((r) => setTimeout(r, 20))
    expect(read).toHaveBeenCalledTimes(2)
    stop()
  })
})
