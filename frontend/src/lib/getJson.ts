import { toast } from 'sonner'
import { t } from '../i18n/scope/shell'

/**
 * A request the server refused: its own sentence (`detail`) as the
 * message, else the path and the status; the status and the parsed body
 * ride along. Every read and write in the app fails with this one shape —
 * a network failure stays the browser's own TypeError, with no status.
 */
export class ApiError extends Error {
  status: number
  body: unknown
  constructor(message: string, status: number, body: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.body = body
  }
}

/**
 * GET a JSON endpoint; a non-2xx answer is an ApiError carrying the
 * server's own sentence (`detail`), as a refused write does.
 */
export async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return (await answered(path, signal)).json() as Promise<T>
}

/**
 * GET an endpoint that answers in plain text (a pack, a log). Refused the
 * same way `getJson` is — an error page is never handed on as the text.
 */
export async function getText(path: string, signal?: AbortSignal): Promise<string> {
  return (await answered(path, signal)).text()
}

/**
 * The response of a read that answered 2xx; an ApiError otherwise. A read
 * with a `body` is a POST. A 304 comes back as it is: only a caller that
 * sent If-None-Match itself ever sees one.
 */
export async function answered(path: string, signal?: AbortSignal, headers?: HeadersInit, body?: unknown): Promise<Response> {
  const res = await fetch(path, body !== undefined
    ? { method: 'POST', headers: { 'content-type': 'application/json', ...headers }, body: JSON.stringify(body), signal }
    : headers ? { signal, headers } : { signal })
  if (!res.ok && res.status !== 304) {
    const text = await res.text().catch(() => '')
    let data: unknown = text
    try { data = JSON.parse(text) } catch { /* not JSON: the text is the body */ }
    throw new ApiError(detailOf(data) || t('{path} answered {status}', { path, status: res.status }), res.status, data)
  }
  return res
}

/**
 * A refused read (the server answered, not 2xx) as `fallback`; a network
 * failure still throws. `getJson(url).catch(refused({ items: [] }))`.
 */
export const refused = <F,>(fallback: F) => (e: unknown): F => {
  if ((e as { status?: number } | null)?.status) return fallback
  throw e
}

/**
 * How long a write goes on being sent again after "busy, retry" before its
 * refusal is shown. A backup of the operator's data was measured at 53 s (a
 * 702 MB copy, 15 Dec); before the server refused instead of waiting, a
 * write simply waited that long.
 */
export const BUSY_WAIT_TOTAL_MS = 120_000
/** The longest one wait between two sends, whatever the server names. */
const BUSY_WAIT_MAX_MS = 5_000

/**
 * Task writes the page sends without a request_id and still sends again
 * after «a backup or restore is in progress» or «another task write is still
 * running»: for each of them the server's
 * refusal is proved to leave the data folder as it was, byte for byte, and
 * the same request sent after the backup to write once
 * (backend/tests/test_backup_under_load.py, _UNNAMED_ROUTES — the two lists
 * are kept the same). A route not proved there is not here.
 */
export const BUSY_UNNAMED = /^\/api\/tasks(?:\/[^/?#]+\/(?:update|turn|archive|easy|move|delete))?$/
/** The server's sentences for that refusal (backend/backend/taskreview.py, task_write_guard). */
const BUSY_SENTENCES = ['backup or restore is in progress', 'Another task write is still running']

/** The wait a 503 names in Retry-After (seconds), or null when it names none. */
function retryAfterMs(res: Response): number | null {
  const raw = res.headers?.get('retry-after')
  if (raw == null || raw.trim() === '') return null
  const seconds = Number(raw)
  return Number.isFinite(seconds) && seconds >= 0 ? Math.min(seconds * 1000, BUSY_WAIT_MAX_MS) : null
}

const pause = (ms: number, signal?: AbortSignal) => new Promise<void>((resolve, reject) => {
  const timer = setTimeout(() => { signal?.removeEventListener('abort', stop); resolve() }, ms)
  const stop = () => { clearTimeout(timer); reject(signal!.reason ?? new DOMException('Aborted', 'AbortError')) }
  signal?.addEventListener('abort', stop, { once: true })
})

/** One key per write, reused until the server confirms the result. */
export function newRequestId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('')
}

/**
 * POST a JSON body (an empty object when there is nothing to say); the
 * parsed answer, or an Error carrying the server's own sentence (`detail`)
 * — never a bare status code, which tells nobody anything. The answer is
 * `unknown` until the caller names its shape.
 *
 * A write that names itself (`request_id`) and is answered 503 with
 * Retry-After — the server is busy, as while a backup runs — is sent again,
 * the same body under the same id, after the wait the server names: the id
 * makes the write happen once however many times it is sent. Once the waits
 * add up to BUSY_WAIT_TOTAL_MS the refusal is thrown as any other.
 *
 * A write without an id is sent again only on the routes of BUSY_UNNAMED
 * and only after exactly that refusal — the server's «a backup or restore
 * is in progress» or «another task write is still running», which it gives
 * before it writes anything. After any
 * other answer, or none (a timeout, a broken connection), it is never sent
 * twice: the write may have happened.
 */
export async function postJson<T = unknown>(
  path: string, body: unknown = {}, signal?: AbortSignal, options?: Pick<RequestInit, 'keepalive'>,
): Promise<T> {
  const payload = JSON.stringify(body)
  const named = typeof (body as { request_id?: unknown } | null)?.request_id === 'string'
  for (let waited = 0; ;) {
    let res: Response
    let data: unknown
    try {
      res = await fetch(path, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: payload,
        signal,
        keepalive: options?.keepalive,
      })
      data = await res.json().catch((error: unknown) => {
        const expectsJson = res.status !== 204 && res.headers?.get('content-type')?.includes('application/json')
        if (res.ok && (expectsJson || !(error instanceof SyntaxError))) throw error
        return {}
      })
    } catch (error) {
      if (signal?.aborted || !(error instanceof TypeError || error instanceof SyntaxError)) throw error
      throw new TypeError(t('The server did not confirm the write. Reconnect to Slightly Parallel. Check the saved data before retrying.'), { cause: error })
    }
    if (res.ok) return data as T
    const again = named || (BUSY_UNNAMED.test(path) && BUSY_SENTENCES.some((said) => detailOf(data).includes(said)))
    const wait = again && res.status === 503 && waited < BUSY_WAIT_TOTAL_MS ? retryAfterMs(res) : null
    if (wait == null) throw new ApiError(detailOf(data) || t('{path} answered {status}', { path, status: res.status }), res.status, data)
    // A wait of nothing still counts, so a server that names 0 cannot be asked for ever.
    waited += Math.max(wait, 250)
    await pause(wait, signal)
  }
}

/** The sentence a refused write carries, whatever shape FastAPI put it in. */
export function detailOf(data: unknown): string {
  const d = (data as { detail?: unknown } | null)?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d)) return d.map((x) => String((x as { msg?: string })?.msg ?? x)).join('; ')
  return ''
}

/** The one way a failed write is shown: the server's own message, as a toast. */
export const fail = (e: unknown) => toast.error(String((e as Error).message))
