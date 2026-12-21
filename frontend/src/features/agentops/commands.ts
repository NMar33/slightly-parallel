import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef } from 'react'
import { ApiError, postJson } from '../../lib/getJson'

type Operation = 'ops_graph' | 'ops_access' | 'ops_spawn'

interface Result {
  version?: number
  team_id?: string
  items?: { name: string; stage: string; reason?: string; error?: string; failure?: string }[]
}

export function useCommand(project: string) {
  const client = useQueryClient()
  // A lost response leaves the operation unconfirmed, even if the operator edits the form.
  const requestId = useRef<string | null>(null)
  const command = useMutation({
    mutationFn: ({ op, body }: { op: Operation; body: Record<string, unknown> }) =>
      postJson<Result>('/api/agentops/' + op, { ...body, project, request_id: requestId.current ??= crypto.randomUUID() }),
    retry: false,
    onSuccess: () => { requestId.current = null },
    onSettled: () => client.invalidateQueries({ queryKey: ['agentops', project] }),
  })
  function reset() {
    requestId.current = null
    command.reset()
  }
  const error = command.error
  const detail = error instanceof ApiError
    ? (error.body as { detail?: { reason?: unknown; next_step?: unknown } } | null)?.detail
    : undefined
  const refusal = typeof detail?.reason === 'string'
    ? [detail.reason, detail.next_step].filter(value => typeof value === 'string' && value).join(' · ')
    : error?.message
  return { ...command, reset, refusal }
}
