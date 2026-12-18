import { useCallback, useRef, useSyncExternalStore } from 'react'
import { useMutation, useQueryClient, type QueryClient, type UseMutationOptions } from '@tanstack/react-query'

const DEFAULT_KEY = '__default__'

export interface KeyedCallCallbacks<TData, TError, TVariables> {
  onSuccess?: (data: TData, variables: TVariables) => void
  onError?: (error: TError, variables: TVariables) => void
  onSettled?: (data: TData | undefined, error: TError | null, variables: TVariables) => void
}

export interface UseKeyedMutationOptions<
  TData,
  TError = Error,
  TVariables = void,
  TContext = unknown,
> extends UseMutationOptions<TData, TError, TVariables, TContext> {
  /** Group pending/error tracking by item, row, or chat key. */
  keyOf?: (variables: TVariables) => string
  /** Optional per-QueryClient scope shared across sibling controls mutating the same entity. */
  sharedScope?: string
}

interface KeyedState<TError> {
  pending: Record<string, number>
  errors: Record<string, TError>
}

export interface KeyedMutationResult<TData, TError = Error, TVariables = void> {
  mutate: (variables: TVariables, callbacks?: KeyedCallCallbacks<TData, TError, TVariables>) => void
  mutateAsync: (
    variables: TVariables,
    callbacks?: KeyedCallCallbacks<TData, TError, TVariables>,
  ) => Promise<TData>
  isPending: boolean
  isPendingFor: (key: string) => boolean
  pendingKeys: readonly string[]
  errorFor: (key: string) => TError | undefined
  clearError: (key: string) => void
  reset: () => void
}

class KeyedStore {
  private pending: Record<string, number> = {}
  private errors: Record<string, unknown> = {}
  private seq: Record<string, number> = {}
  private listeners = new Set<() => void>()
  private snapshot: KeyedState<unknown> = { pending: {}, errors: {} }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  getSnapshot = (): KeyedState<unknown> => this.snapshot

  private emit(): void {
    this.snapshot = {
      pending: { ...this.pending },
      errors: { ...this.errors },
    }
    for (const listener of this.listeners) listener()
  }

  begin(key: string): number {
    const nextSeq = (this.seq[key] ?? 0) + 1
    this.seq[key] = nextSeq
    this.pending[key] = (this.pending[key] ?? 0) + 1
    delete this.errors[key]
    this.emit()
    return nextSeq
  }

  succeed(key: string, callSeq: number): void {
    if (this.seq[key] === callSeq && key in this.errors) {
      delete this.errors[key]
      this.emit()
    }
  }

  fail(key: string, callSeq: number, err: unknown): void {
    if (this.seq[key] === callSeq) {
      this.errors[key] = err
      this.emit()
    }
  }

  end(key: string): void {
    const nextCount = (this.pending[key] ?? 1) - 1
    if (nextCount > 0) this.pending[key] = nextCount
    else delete this.pending[key]
    this.emit()
  }

  clearError(key: string): void {
    if (!(key in this.errors)) return
    delete this.errors[key]
    this.emit()
  }

  resetErrors(): void {
    if (Object.keys(this.errors).length === 0) return
    this.errors = {}
    this.emit()
  }
}

const scopedStores = new WeakMap<QueryClient, Map<string, KeyedStore>>()

function getScopedStore(queryClient: QueryClient, scope: string): KeyedStore {
  let byScope = scopedStores.get(queryClient)
  if (!byScope) {
    byScope = new Map()
    scopedStores.set(queryClient, byScope)
  }
  let store = byScope.get(scope)
  if (!store) {
    store = new KeyedStore()
    byScope.set(scope, store)
  }
  return store
}

/**
 * Wrapper around React Query's `useMutation` that preserves per-call callbacks
 * and tracks pending/error state per key across overlapping mutations.
 *
 * Plain `mutation.mutate(vars, { onSuccess, onError, onSettled })` drops the
 * earlier call's callbacks whenever a second call starts before the first
 * settles, and `mutation.variables` only remembers the most recent call.
 * `useKeyedMutation` binds each call's callbacks to its own `mutateAsync`
 * promise and counts in-flight calls per key. Passing `scope` shares pending
 * and error state across sibling controls on the same `QueryClient`.
 */
export function useKeyedMutation<
  TData,
  TError = Error,
  TVariables = void,
  TContext = unknown,
>(
  options: UseKeyedMutationOptions<TData, TError, TVariables, TContext>,
): KeyedMutationResult<TData, TError, TVariables> {
  const { keyOf, sharedScope, ...mutationOptions } = options
  const queryClient = useQueryClient()
  const mutation = useMutation<TData, TError, TVariables, TContext>(mutationOptions)

  const localStoreRef = useRef<KeyedStore | null>(null)
  if (!sharedScope && !localStoreRef.current) {
    localStoreRef.current = new KeyedStore()
  }
  const store = sharedScope ? getScopedStore(queryClient, sharedScope) : localStoreRef.current!

  const state = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot) as KeyedState<TError>

  const keyOfRef = useRef(keyOf)
  keyOfRef.current = keyOf
  const mutateAsyncRef = useRef(mutation.mutateAsync)
  mutateAsyncRef.current = mutation.mutateAsync
  const resetRef = useRef(mutation.reset)
  resetRef.current = mutation.reset
  const storeRef = useRef(store)
  storeRef.current = store

  const mutateAsync = useCallback(
    async (
      variables: TVariables,
      callbacks?: KeyedCallCallbacks<TData, TError, TVariables>,
    ): Promise<TData> => {
      const activeStore = storeRef.current
      const key = keyOfRef.current ? keyOfRef.current(variables) : DEFAULT_KEY
      const seq = activeStore.begin(key)

      let settledData: TData | undefined
      let settledError: TError | null = null
      try {
        const data = await mutateAsyncRef.current(variables)
        settledData = data
        activeStore.succeed(key, seq)
        callbacks?.onSuccess?.(data, variables)
        return data
      } catch (err) {
        const typedErr = err as TError
        settledError = typedErr
        activeStore.fail(key, seq, typedErr)
        callbacks?.onError?.(typedErr, variables)
        throw err
      } finally {
        activeStore.end(key)
        callbacks?.onSettled?.(settledData, settledError, variables)
      }
    },
    [],
  )

  const mutate = useCallback(
    (variables: TVariables, callbacks?: KeyedCallCallbacks<TData, TError, TVariables>) => {
      void mutateAsync(variables, callbacks).catch(() => {
        // Error was already forwarded to hook-level and per-call onError handlers.
      })
    },
    [mutateAsync],
  )

  const clearError = useCallback((key: string) => {
    storeRef.current.clearError(key)
  }, [])

  const reset = useCallback(() => {
    storeRef.current.resetErrors()
    resetRef.current()
  }, [])

  const pendingKeys = Object.keys(state.pending)
  return {
    mutate,
    mutateAsync,
    isPending: pendingKeys.length > 0,
    isPendingFor: (key: string) => (store.getSnapshot().pending[key] ?? 0) > 0,
    pendingKeys,
    errorFor: (key: string) => state.errors[key],
    clearError,
    reset,
  }
}
