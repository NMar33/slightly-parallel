import { useQuery } from '@tanstack/react-query'

import { lensApi, qk } from '../../../lib/api'
import { postJson } from '../../../lib/getJson'
import { OPERATOR_ACTOR } from '../types'
import type { TaskRow } from './model'

const FILTER = { review_queue: 'yes' }

export type ReviewTask = Pick<TaskRow, 'id' | 'status' | 'agent_done_at' | 'agent_done_by' | 'agent_done_note'
  | 'handover_note_id' | 'handover_note_version'>

export type ReviewStamp = { by: string; at: string; note: string; note_id: string; version: string }
export type ReviewSelection = { status: string; report: ReviewStamp }

export function reportStamp(task: ReviewTask): ReviewStamp {
  return {
    by: task.agent_done_by ?? '', at: task.agent_done_at ?? '', note: task.agent_done_note ?? '',
    note_id: task.agent_done_by ? task.handover_note_id ?? '' : '',
    version: task.agent_done_by ? String(task.handover_note_version ?? '') : '',
  }
}

export function reviewKey(task: ReviewTask): string {
  return JSON.stringify([task.id, reportStamp(task)])
}

export function useReviewQueue() {
  return useQuery({
    queryKey: qk.lensList('tasks', FILTER),
    queryFn: ({ signal }) => lensApi.list('tasks', 'tasks', FILTER, signal),
    staleTime: 4_000,
  })
}

export function acceptReview(taskId: string, selection: ReviewSelection, batch = false) {
  return postJson('/api/tasks/' + encodeURIComponent(taskId) + '/accept',
    { actor: OPERATOR_ACTOR, ...selection, ...(batch ? { batch: true } : {}) })
}
