import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { SETTINGS_QUERY_KEY } from '../../lib/settings'
import { MODE, projectQuery, useProjectView } from './snapshot'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

/** A server that answers each read with the next of `answers`. */
function serve(...answers: (() => Response)[]) {
  const sent: { tag: string | null; body: unknown }[] = []
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    sent.push({ tag: new Headers(init.headers).get('if-none-match'), body: JSON.parse(String(init.body)) })
    return answers[sent.length - 1]!()
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(SETTINGS_QUERY_KEY, { groups: [{ settings: [{ key: MODE, value: true }] }] })
  return { sent, client, read: (overview = false) => client.fetchQuery({ ...projectQuery('app', overview), staleTime: 0 }) }
}
const whole = (etag?: string) => () => Response.json(fixture, { headers: etag ? { etag } : {} })
const same = () => new Response(null, { status: 304 })

it('returns the view it has on 304, by reference, and draws nothing again', async () => {
  const { sent, client, read } = serve(whole('W/"a b"'), same)
  let drawn = 0
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(() => { drawn++; return useProjectView('app') }, { wrapper })
  await waitFor(() => expect(result.current.view?.teams.length).toBeGreaterThan(0))
  const first = result.current.view
  const before = drawn
  await read()
  expect(sent.map(s => s.tag)).toEqual([null, 'W/"a b"'])
  expect(sent[1]!.body).toEqual({ project: 'app' })
  expect(result.current.view).toBe(first)
  expect(drawn).toBe(before)
})

it('forgets the tag when an answer has none', async () => {
  const { sent, read } = serve(whole('"a"'), whole(), whole())
  await read(); await read(); await read()
  expect(sent.map(s => s.tag)).toEqual([null, '"a"', null])
})

it('keeps the read with overview apart', async () => {
  const { sent, read } = serve(whole('"a"'), whole())
  await read()
  await read(true)
  expect(sent.map(s => s.tag)).toEqual([null, null])
})

it('still fails with the sentence of the server', async () => {
  const { read } = serve(whole('"a"'), () => Response.json({ detail: 'Operator access required' }, { status: 403 }))
  await read()
  await expect(read()).rejects.toMatchObject({ status: 403, message: 'Operator access required' })
})
