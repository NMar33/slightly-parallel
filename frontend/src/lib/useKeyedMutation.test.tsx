import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { useKeyedMutation } from './useKeyedMutation'

function makeWrapper() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
}

describe('useKeyedMutation', () => {
  it('runs every overlapping call callback even when responses settle out of order', async () => {
    const deferred = new Map<string, { resolve: (v: string) => void; reject: (e: Error) => void }>()
    const { result } = renderHook(
      () =>
        useKeyedMutation<string, Error, { id: string }>({
          keyOf: (v) => v.id,
          mutationFn: ({ id }) =>
            new Promise<string>((resolve, reject) => {
              deferred.set(id, { resolve, reject })
            }),
        }),
      { wrapper: makeWrapper() },
    )

    const events: string[] = []
    act(() => {
      result.current.mutate(
        { id: 'a' },
        {
          onError: (e) => events.push(`err:a:${e.message}`),
          onSettled: () => events.push('settled:a'),
        },
      )
      result.current.mutate(
        { id: 'b' },
        {
          onSuccess: (d) => events.push(`ok:b:${d}`),
          onSettled: () => events.push('settled:b'),
        },
      )
    })

    expect(result.current.isPending).toBe(true)
    expect(result.current.isPendingFor('a')).toBe(true)
    expect(result.current.isPendingFor('b')).toBe(true)
    await waitFor(() => expect(deferred.size).toBe(2))

    // B resolves BEFORE A fails: A's pending state, onError, and onSettled must all survive.
    await act(async () => {
      deferred.get('b')!.resolve('done-b')
    })
    await waitFor(() => expect(result.current.isPendingFor('b')).toBe(false))
    expect(result.current.isPendingFor('a')).toBe(true)

    await act(async () => {
      deferred.get('a')!.reject(new Error('conflict'))
    })
    await waitFor(() => expect(result.current.isPending).toBe(false))

    expect(events).toEqual(['ok:b:done-b', 'settled:b', 'err:a:conflict', 'settled:a'])
    expect(result.current.errorFor('a')?.message).toBe('conflict')
    expect(result.current.errorFor('b')).toBeUndefined()
  })

  it('tracks overlapping calls on the same key with a counter and ignores stale errors', async () => {
    const deferred: Array<{ resolve: (v: string) => void; reject: (e: Error) => void }> = []
    const { result } = renderHook(
      () =>
        useKeyedMutation<string, Error, { id: string; v: number }>({
          keyOf: (x) => x.id,
          mutationFn: () =>
            new Promise<string>((resolve, reject) => {
              deferred.push({ resolve, reject })
            }),
        }),
      { wrapper: makeWrapper() },
    )

    const onError1 = vi.fn()
    const onSuccess2 = vi.fn()
    act(() => {
      result.current.mutate({ id: 'x', v: 1 }, { onError: onError1 })
      result.current.mutate({ id: 'x', v: 2 }, { onSuccess: onSuccess2 })
    })

    expect(result.current.isPendingFor('x')).toBe(true)
    await waitFor(() => expect(deferred).toHaveLength(2))

    // Call 2 succeeds first; key stays pending while call 1 is still in flight.
    await act(async () => {
      deferred[1].resolve('v2')
    })
    expect(onSuccess2).toHaveBeenCalledWith('v2', { id: 'x', v: 2 })
    expect(result.current.isPendingFor('x')).toBe(true)
    await waitFor(() => expect(deferred).toHaveLength(2))

    // Call 1 fails late: callback fires, pending clears, but stale error does not overwrite call 2.
    await act(async () => {
      deferred[0].reject(new Error('stale'))
    })
    await waitFor(() => expect(result.current.isPendingFor('x')).toBe(false))
    expect(onError1).toHaveBeenCalled()
    expect(result.current.errorFor('x')).toBeUndefined()
  })

  it('shares pending state across sibling hooks with the same scope on one QueryClient only', async () => {
    const deferred: Array<(v: string) => void> = []
    const sharedWrapper = makeWrapper()
    const otherWrapper = makeWrapper()

    const first = renderHook(
      () =>
        useKeyedMutation<string, Error, { id: string }>({
          sharedScope: 'entity-a',
          keyOf: (x) => x.id,
          mutationFn: () => new Promise<string>((resolve) => { deferred.push(resolve) }),
        }),
      { wrapper: sharedWrapper },
    )
    const sibling = renderHook(
      () =>
        useKeyedMutation<string, Error, { id: string }>({
          sharedScope: 'entity-a',
          keyOf: (x) => x.id,
          mutationFn: async () => 'unused',
        }),
      { wrapper: sharedWrapper },
    )
    const isolated = renderHook(
      () =>
        useKeyedMutation<string, Error, { id: string }>({
          sharedScope: 'entity-a',
          keyOf: (x) => x.id,
          mutationFn: async () => 'unused',
        }),
      { wrapper: otherWrapper },
    )

    act(() => {
      first.result.current.mutate({ id: 'item-1' })
    })

    expect(first.result.current.isPendingFor('item-1')).toBe(true)
    expect(sibling.result.current.isPendingFor('item-1')).toBe(true)
    expect(sibling.result.current.isPendingFor('item-2')).toBe(false)
    expect(isolated.result.current.isPendingFor('item-1')).toBe(false)

    await waitFor(() => expect(deferred).toHaveLength(1))
    await act(async () => {
      deferred[0]('done')
    })
    await waitFor(() => expect(sibling.result.current.isPendingFor('item-1')).toBe(false))
  })
})
