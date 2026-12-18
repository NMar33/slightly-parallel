import { useCallback, useEffect, useRef, useState } from 'react'
import { useMutation, type UseMutationOptions } from '@tanstack/react-query'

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

/**
 * Wrapper around React Query's `useMutation` that preserves per-call callbacks
 * and tracks pending/error state per key across overlapping mutations.
 *
 * Plain `mutation.mutate(vars, { onSuccess, onError, onSettled })` drops the
 * earlier call's callbacks whenever a second call starts before the first
 * settles, and `mutation.variables` only remembers the most recent call.
 * `useKeyedMutation` binds each call's callbacks to its own `mutateAsync`
 * promise and counts in-flight calls per key.
 */
export function useKeyedMutation<
  TData,
  TError = Error,
  TVariables = void,
  TContext = unknown,
>(
  options: UseKeyedMutationOptions<TData, TError, TVariables, TContext>,
): KeyedMutationResult<TData, TError, TVariables> {
  const { keyOf, ...mutationOptions } = options
  const mutation = useMutation<TData, TError, TVariables, TContext>(mutationOptions)

  const [state, setState] = useState<KeyedState<TError>>({ pending: {}, errors: {} })

  const keyOfRef = useRef(keyOf)
  keyOfRef.current = keyOf
  const mutateAsyncRef = useRef(mutation.mutateAsync)
  mutateAsyncRef.current = mutation.mutateAsync
  const resetRef = useRef(mutation.reset)
  resetRef.current = mutation.reset

  const mountedRef = useRef(true)
  const pendingRef = useRef<Record<string, number>>({})
  const errorsRef = useRef<Record<string, TError>>({})
  const seqRef = useRef<Record<string, number>>({})

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const publish = useCallback(() => {
    if (!mountedRef.current) return
    setState({
      pending: { ...pendingRef.current },
      errors: { ...errorsRef.current },
    })
  }, [])

  const mutateAsync = useCallback(
    async (
      variables: TVariables,
      callbacks?: KeyedCallCallbacks<TData, TError, TVariables>,
    ): Promise<TData> => {
      const key = keyOfRef.current ? keyOfRef.current(variables) : DEFAULT_KEY
      const seq = (seqRef.current[key] ?? 0) + 1
      seqRef.current[key] = seq
      pendingRef.current[key] = (pendingRef.current[key] ?? 0) + 1
      delete errorsRef.current[key]
      publish()

      let settledData: TData | undefined
      let settledError: TError | null = null
      try {
        const data = await mutateAsyncRef.current(variables)
        settledData = data
        if (seqRef.current[key] === seq) {
          delete errorsRef.current[key]
        }
        callbacks?.onSuccess?.(data, variables)
        return data
      } catch (err) {
        const typedErr = err as TError
        settledError = typedErr
        if (seqRef.current[key] === seq) {
          errorsRef.current[key] = typedErr
        }
        callbacks?.onError?.(typedErr, variables)
        throw err
      } finally {
        const nextCount = (pendingRef.current[key] ?? 1) - 1
        if (nextCount > 0) pendingRef.current[key] = nextCount
        else delete pendingRef.current[key]
        publish()
        callbacks?.onSettled?.(settledData, settledError, variables)
      }
    },
    [publish],
  )

  const mutate = useCallback(
    (variables: TVariables, callbacks?: KeyedCallCallbacks<TData, TError, TVariables>) => {
      void mutateAsync(variables, callbacks).catch(() => {
        // Error was already forwarded to hook-level and per-call onError handlers.
      })
    },
    [mutateAsync],
  )

  const clearError = useCallback(
    (key: string) => {
      if (!(key in errorsRef.current)) return
      delete errorsRef.current[key]
      publish()
    },
    [publish],
  )

  const reset = useCallback(() => {
    errorsRef.current = {}
    publish()
    resetRef.current()
  }, [publish])

  const pendingKeys = Object.keys(state.pending)
  return {
    mutate,
    mutateAsync,
    isPending: pendingKeys.length > 0,
    isPendingFor: (key: string) => (state.pending[key] ?? 0) > 0,
    pendingKeys,
    errorFor: (key: string) => state.errors[key],
    clearError,
    reset,
  }
}
