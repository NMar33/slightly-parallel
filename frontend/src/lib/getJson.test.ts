import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, BUSY_UNNAMED, BUSY_WAIT_TOTAL_MS, detailOf, getJson, getText, postJson, refused } from './getJson'

const answer = (status: number, body: unknown) =>
  vi.fn(async () => ({ ok: status < 400, status, json: async () => body }))

describe('postJson', () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each(['request', 'response', 'truncated JSON'])('reports an unconfirmed write if the %s connection breaks', async (when) => {
    const broken = when === 'truncated JSON' ? new SyntaxError('Unexpected end of JSON') : new TypeError('connection closed')
    const fetcher = when === 'request' ? vi.fn().mockRejectedValue(broken)
      : vi.fn().mockResolvedValue({ ok: true, headers: new Headers({ 'content-type': 'application/json' }), json: async () => { throw broken } })
    vi.stubGlobal('fetch', fetcher)
    await expect(postJson('/api/tasks/tk_1/update', { title: 'after restart' }))
      .rejects.toThrow('Check the saved data before retrying')
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('keeps a final visibility pulse alive across page exit', async () => {
    const send = vi.fn().mockResolvedValue(new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', send)
    await postJson('/api/notes/nt_demo/visible', {}, undefined, { keepalive: true })
    expect(send).toHaveBeenCalledWith('/api/notes/nt_demo/visible', expect.objectContaining({
      keepalive: true, method: 'POST', body: '{}',
    }))
  })

  it('returns the parsed answer', async () => {
    vi.stubGlobal('fetch', answer(200, { metadata: { id: 'tk_1' }, existing: true }))
    const data = await postJson<{ existing?: boolean }>('/api/tasks', { title: 'x' })
    expect(data.existing).toBe(true)
  })

  it("throws the server's own sentence on a refusal, not the status code", async () => {
    vi.stubGlobal('fetch', answer(422, { detail: "task.status 'Done' is not a known value — use one of: todo, doing" }))
    await expect(postJson('/api/tasks/tk_1/update', { status: 'Done' }))
      .rejects.toThrow("task.status 'Done' is not a known value — use one of: todo, doing")
  })

  it('falls back to the path and status when there is no sentence', async () => {
    vi.stubGlobal('fetch', answer(500, {}))
    await expect(postJson('/api/x', {})).rejects.toThrow('/api/x answered 500')
  })
})

describe('detailOf', () => {
  it('reads a string detail and a validation list alike', () => {
    expect(detailOf({ detail: 'no' })).toBe('no')
    expect(detailOf({ detail: [{ msg: 'a' }, { msg: 'b' }] })).toBe('a; b')
    expect(detailOf(null)).toBe('')
  })
})

describe('getJson', () => {
  afterEach(() => vi.unstubAllGlobals())
  it("throws the server's sentence and keeps the status", async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 404, text: async () => '{"detail":"task not found: tk_x"}' })))
    await expect(getJson('/api/tasks/tk_x')).rejects.toMatchObject({ message: 'task not found: tk_x', status: 404 })
  })
})

describe('refused', () => {
  it('turns a refused read into the fallback, and lets a network failure through', async () => {
    await expect(Promise.reject(Object.assign(new Error('no'), { status: 404 })).catch(refused([]))).resolves.toEqual([])
    await expect(Promise.reject(new TypeError('Failed to fetch')).catch(refused([]))).rejects.toThrow('Failed to fetch')
  })
})

describe('getText', () => {
  afterEach(() => vi.unstubAllGlobals())
  it('hands back the text of a good answer', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, text: async () => '## L1 — the document' })))
    await expect(getText('/api/docs/d1/pack')).resolves.toBe('## L1 — the document')
  })
  it('refuses an error page instead of handing it on as the text', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 404, text: async () => '{"detail":"document not found: d1"}' })))
    await expect(getText('/api/docs/d1/pack')).rejects.toMatchObject({ message: 'document not found: d1', status: 404 })
  })
})

describe('postJson with nothing to say', () => {
  afterEach(() => vi.unstubAllGlobals())
  it('sends an empty object, not "undefined"', async () => {
    const fetched = vi.fn(async (_path: string, _init?: { body?: string }) => ({ ok: true, status: 200, json: async () => ({}) }))
    vi.stubGlobal('fetch', fetched)
    await postJson('/api/time/t1/stop')
    expect(fetched.mock.calls[0]![1]!.body).toBe('{}')
  })
})

describe('one error shape', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('a refused write carries its status, as a refused read does', async () => {
    vi.stubGlobal('fetch', answer(409, { detail: 'taken' }))
    await expect(postJson('/api/x', {})).rejects.toMatchObject({ name: 'ApiError', message: 'taken', status: 409 })
  })

  it('the typed client fails the way getJson does', async () => {
    const { api } = await import('./api')
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, text: async () => '{"detail":"warming up"}' })))
    const err = await api.snapshot().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err).toMatchObject({ message: 'warming up', status: 503, body: { detail: 'warming up' } })
  })
})

describe('postJson while the server is busy (a backup holds task writes)', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

  const BACKUP = 'A backup or restore is in progress; retry shortly.'
  const WRITER = 'Another task write is still running; retry shortly.'
  const busy = (detail = BACKUP) => ({
    ok: false, status: 503, headers: new Headers({ 'retry-after': '2', 'content-type': 'application/json' }),
    json: async () => ({ detail }),
  })
  const done = (body: unknown) => ({ ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body })

  it('sends a named write again, the same body under the same id, and answers once without an error', async () => {
    vi.useFakeTimers()
    const fetcher = vi.fn().mockResolvedValueOnce(busy()).mockResolvedValueOnce(busy()).mockResolvedValueOnce(done({ ok: true, op_id: 'op_1' }))
    vi.stubGlobal('fetch', fetcher)
    const body = { request_id: 'r-1', action: 'accept_to_done', expected_submission_id: 'sub_1' }
    const write = postJson<{ op_id: string }>('/api/tasks/tk_1/verdict', body)
    await vi.advanceTimersByTimeAsync(2000)
    expect(fetcher).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(2000)
    await expect(write).resolves.toEqual({ ok: true, op_id: 'op_1' })
    expect(fetcher).toHaveBeenCalledTimes(3)
    // Every send is the same request: the id makes it one write on the server.
    expect(new Set(fetcher.mock.calls.map((call) => String(call[1].body)))).toEqual(new Set([JSON.stringify(body)]))
  })

  it('gives up once the waits add up to the bound, with the server\'s own sentence', async () => {
    vi.useFakeTimers()
    const fetcher = vi.fn().mockImplementation(async () => busy())
    vi.stubGlobal('fetch', fetcher)
    const write = postJson('/api/tasks/tk_1/verdict', { request_id: 'r-2' })
    const refusedWrite = expect(write).rejects.toMatchObject({ status: 503, message: expect.stringContaining('backup or restore is in progress') })
    await vi.advanceTimersByTimeAsync(BUSY_WAIT_TOTAL_MS + 100)
    await refusedWrite
    // Two seconds a wait: the first send and one more for each wait inside the bound.
    expect(fetcher).toHaveBeenCalledTimes(BUSY_WAIT_TOTAL_MS / 2000 + 1)
  })

  it('outlasts a backup as long as the one measured on the operator\'s data (53 s)', async () => {
    vi.useFakeTimers()
    let backupOver = false
    const fetcher = vi.fn().mockImplementation(async () => (backupOver ? done({ ok: true }) : busy()))
    vi.stubGlobal('fetch', fetcher)
    const write = postJson('/api/tasks/tk_1/verdict', { request_id: 'r-long' })
    await vi.advanceTimersByTimeAsync(53_000)
    backupOver = true
    await vi.advanceTimersByTimeAsync(2000)
    await expect(write).resolves.toEqual({ ok: true })
  })

  it.each([BACKUP, WRITER].flatMap((detail) => ([
    ['/api/tasks', { title: 'x' }],
    ['/api/tasks/tk_1/update', { status: 'doing' }],
    ['/api/tasks/tk_1/turn', { text: 'next' }],
    ['/api/tasks/tk_1/archive', {}],
    ['/api/tasks/tk_1/easy', { marked: true }],
    ['/api/tasks/tk_1/move', { to: 'beta' }],
    ['/api/tasks/tk_1/delete', {}],
  ] as const).map(([path, body]) => [path, detail, body] as const)))('sends %s again without a request_id after «%s», and it lands once', async (path, detail, body) => {
    vi.useFakeTimers()
    const fetcher = vi.fn().mockResolvedValueOnce(busy(detail)).mockResolvedValueOnce(done({ ok: true }))
    vi.stubGlobal('fetch', fetcher)
    const write = postJson(path, body)
    await vi.advanceTimersByTimeAsync(2000)
    await expect(write).resolves.toEqual({ ok: true })
    expect(fetcher).toHaveBeenCalledTimes(2)
    expect(fetcher.mock.calls[1]![1].body).toBe(fetcher.mock.calls[0]![1].body)
  })

  it('the unnamed routes are exactly the ones the server test proves', () => {
    // backend/tests/test_backup_under_load.py, _UNNAMED_ROUTES.
    const proved = ['/api/tasks', '/api/tasks/tk_1/update', '/api/tasks/tk_1/turn', '/api/tasks/tk_1/archive',
      '/api/tasks/tk_1/easy', '/api/tasks/tk_1/move', '/api/tasks/tk_1/delete']
    const not = ['/api/tasks/tk_1/restore', '/api/tasks/tk_1/accept', '/api/tasks/tk_1/send-back', '/api/tasks/tk_1/lane-choice',
      '/api/tasks/lanes/promote', '/api/tasks/tk_1/update/extra', '/api/notes/write', '/api/backup/run', '/api/tasks/tk_1']
    expect(proved.filter((p) => !BUSY_UNNAMED.test(p))).toEqual([])
    expect(not.filter((p) => BUSY_UNNAMED.test(p))).toEqual([])
  })

  it('never sends an unnamed write twice on a route that is not proved, or after another busy answer', async () => {
    const fetcher = vi.fn().mockImplementation(async () => busy())
    vi.stubGlobal('fetch', fetcher)
    await expect(postJson('/api/notes/write', { text: 'x' })).rejects.toMatchObject({ status: 503 })
    expect(fetcher).toHaveBeenCalledTimes(1)
    const other = vi.fn().mockResolvedValue({
      ok: false, status: 503, headers: new Headers({ 'retry-after': '2' }), json: async () => ({ detail: 'a move holds the task' }),
    })
    vi.stubGlobal('fetch', other)
    await expect(postJson('/api/tasks/tk_1/update', { status: 'doing' })).rejects.toThrow('a move holds the task')
    expect(other).toHaveBeenCalledTimes(1)
  })

  it('never sends an unnamed write twice when no answer came: the write may have happened', async () => {
    const fetcher = vi.fn().mockRejectedValue(new TypeError('connection closed'))
    vi.stubGlobal('fetch', fetcher)
    await expect(postJson('/api/tasks/tk_1/update', { status: 'doing' })).rejects.toThrow('Check the saved data before retrying')
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('does not resend a 503 that names no wait, nor any other refusal', async () => {
    const plain = vi.fn().mockResolvedValue({ ok: false, status: 503, headers: new Headers(), json: async () => ({ detail: 'a move holds the task' }) })
    vi.stubGlobal('fetch', plain)
    await expect(postJson('/api/tasks/tk_1/verdict', { request_id: 'r-3' })).rejects.toThrow('a move holds the task')
    expect(plain).toHaveBeenCalledTimes(1)
    const conflict = vi.fn().mockResolvedValue({ ok: false, status: 409, headers: new Headers({ 'retry-after': '2' }), json: async () => ({ detail: 'stale' }) })
    vi.stubGlobal('fetch', conflict)
    await expect(postJson('/api/tasks/tk_1/verdict', { request_id: 'r-4' })).rejects.toThrow('stale')
    expect(conflict).toHaveBeenCalledTimes(1)
  })

  it('stops waiting when the caller aborts', async () => {
    vi.useFakeTimers()
    const fetcher = vi.fn().mockImplementation(async () => busy())
    vi.stubGlobal('fetch', fetcher)
    const stop = new AbortController()
    const write = postJson('/api/tasks/tk_1/verdict', { request_id: 'r-5' }, stop.signal)
    const aborted = expect(write).rejects.toMatchObject({ name: 'AbortError' })
    await vi.advanceTimersByTimeAsync(500)
    stop.abort()
    await aborted
    expect(fetcher).toHaveBeenCalledTimes(1)
  })
})
