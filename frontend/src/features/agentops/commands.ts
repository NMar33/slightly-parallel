import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { ApiError, newRequestId, postJson } from '../../lib/getJson'
import { nextStep, reasonText, type Advised, type Reasoned } from './reasons'

type Operation = 'ops_config' | 'ops_graph' | 'ops_access' | 'ops_spawn' | 'ops_request' | 'ops_work' | 'ops_team' | 'ops_replace' | 'ops_resource' | 'ops_stop'

export interface Edit {
  op: Operation
  body: Record<string, unknown>
}

export interface LaunchItem extends Reasoned, Advised {
  id?: string
  key: string
  version?: number
  name?: string
  stage?: string
  start?: string
  failed_step?: string
  expected?: Record<string, unknown>
  fields?: string[]
  /** Of a preview: the name by the project's template, or why there is none or the typed one differs. */
  names?: Partial<Record<'branch' | 'path', { name?: string; notice?: string; notice_code?: string; notice_args?: unknown }>>
  parameters: Record<string, unknown>
  reason?: string
  error?: string
  failure?: string
  reconciliation?: string
  reconciliation_code?: string
  delivery_status?: string
  delivery_error?: string
  /** Of a launch the server found unsettled, while its terminal can be opened. */
  session_id?: string | null
  assignment_id?: string
  /** Whether the new chat got the source's memory. Absent until the server tried. */
  inherit?: 'inherited' | 'empty' | 'denied' | 'unknown' | null
  assignment?: string
  /** Its assignment is not accepted yet. */
  untaken?: boolean
  /** Of a ready workspace, when the server names them. */
  owner_id?: string | null
  remaining_users?: number
}

export interface Result {
  resource_id?: string
  remaining_users?: number
  status?: string
  cursor?: number
  /** Of stopping an agent: whether its program is known to have ended, or why it is not. */
  stopped?: boolean
  reason?: string
  reason_code?: string
  awaiting_acceptance?: boolean
  /** Of a replacement: the assignments the new participant got. */
  assignments?: string[]
  next_step?: string
  next_step_code?: string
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
  const body = error instanceof ApiError
    ? error.body as Reasoned & Advised & { detail?: { reason?: unknown; next_step?: unknown } } | null : null
  const { reason, next_step: next } = body?.detail ?? {}
  const refusal = error && [reasonText({ ...body, reason: typeof reason === 'string' ? reason : error.message }),
    nextStep({ ...body, next_step: next })].filter(Boolean).join(' · ')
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
