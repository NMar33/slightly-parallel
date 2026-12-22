import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { ApiError, newRequestId, postJson } from '../../lib/getJson'

type Operation = 'ops_config' | 'ops_graph' | 'ops_access' | 'ops_spawn' | 'ops_request' | 'ops_work' | 'ops_team' | 'ops_replace' | 'ops_resource'

export interface Edit {
  op: Operation
  body: Record<string, unknown>
}

export interface LaunchItem {
  id?: string
  key: string
  version?: number
  name?: string
  stage?: string
  start?: string
  failed_step?: string
  expected?: Record<string, unknown>
  fields?: string[]
  parameters: Record<string, unknown>
  reason?: string
  error?: string
  failure?: string
  reconciliation?: string
  delivery_status?: string
  delivery_error?: string
  assignment_id?: string
  /** Whether the new chat got the source's memory. Absent until the server tried. */
  inherit?: 'inherited' | 'empty' | 'denied' | 'unknown' | null
  assignment?: string
  /** Of a ready workspace, when the server names them. */
  owner_id?: string | null
  remaining_users?: number
}

export interface Result {
  resource_id?: string
  remaining_users?: number
  status?: string
  cursor?: number
  awaiting_acceptance?: boolean
  next_step?: string
  effective?: Record<string, unknown>
  sources?: Record<string, unknown>
  grant_id?: string
  dependent_ids?: string[]
  preview?: boolean
  objects?: Record<string, unknown>[]
  changes?: { type: string; id: string; version: number; reason: string; after: Record<string, unknown> }[]
  version?: number
  team_id?: string
  items?: LaunchItem[]
}

export function useCommand(project: string) {
  const client = useQueryClient()
  // A lost response leaves the operation unconfirmed, even if the operator edits the form.
  const requestId = useRef<string | null>(null)
  const command = useMutation({
    mutationFn: ({ op, body }: { op: Operation; body: Record<string, unknown> }) =>
      postJson<Result>('/api/agentops/' + op, { ...body, project, request_id: requestId.current ??= newRequestId() }),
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

export function useReview(project: string, close: () => void) {
  const [edit, setEdit] = useState<Edit>()
  const preview = useCommand(project)
  const save = useCommand(project)
  function review(input: Edit) {
    setEdit(input)
    preview.mutate({ op: input.op, body: { ...input.body, preview: true } })
  }
  const dismiss = () => { if (!save.isPending) close() }
  const back = () => { preview.reset(); setEdit(undefined) }
  return { edit, preview, save, review, dismiss, back }
}
