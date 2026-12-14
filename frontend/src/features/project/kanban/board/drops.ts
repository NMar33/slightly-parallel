/**
 * Where a drop lands: one card (between its new neighbours, by position),
 * a whole batch dragged by its handle, the selection, or the archive. The
 * board builds these each render over its current state.
 */

import { type Dispatch, type SetStateAction } from 'react'
import { toast } from '../../../../components/primitives'
import { ApiError, postJson } from '../../../../lib/getJson'
import { OPERATOR_ACTOR } from '../../types'
import {
  SELECTION,
  agentMoveForDrop,
  isToday,
  laneUpdate as laneWrite,
  normalizeStatus,
  parseBulk,
  parseDropTarget,
  sortKeyForColumn,
  taskInLane,
  taskInLaneProject,
} from '../model'
import type {
  AgentMacroStatus,
  AgentSubstage,
  BallOwner,
  BoardLayer,
  DecodedDropTarget,
  LaneTarget,
  SortMode,
  TaskAgentStateView,
  TaskRow,
} from '../model'
import { ARCHIVE, writeOrder } from './model'
import { localStamp } from './writes'
import { putBack } from '../boardData'
import { t, tn } from '../../../../i18n/scope/project'

const BOARD_REBUILD_REFETCH_DELAY_MS = 250

export type PendingDrop = {
  draggedId: string; targetStatus: string; targetLane?: LaneTarget; beforeTaskId?: string | null
}

/** A card's position as a number; none (an agent's card) sorts last, as the server sorts it. */
export const posOf = (t: TaskRow): number => {
  const n = Number(t.position)
  return t.position !== undefined && t.position !== null && String(t.position).trim() !== '' && Number.isFinite(n)
    ? n : Number.POSITIVE_INFINITY
}

function defaultBallForMove(status: AgentMacroStatus, substage: AgentSubstage): BallOwner {
  if (status === 'doing') return substage === 'verifying' ? 'critic' : 'agent'
  if (status === 'review') return 'operator'
  return ''
}

export function optimisticTaskPatch(
  task: TaskRow,
  decoded: DecodedDropTarget,
  layer: BoardLayer,
  baseUpdates: Partial<TaskRow>,
  stamp: string,
): TaskRow {
  const next: TaskRow = { ...task, ...baseUpdates }
  if (decoded.priority) {
    next.priority = decoded.priority
    next.priority_queue = decoded.priority
  }
  if (decoded.readiness === 'think') {
    next.think_at = stamp
    next.think_by = OPERATOR_ACTOR
    next.easy_at = ''
    next.easy_by = ''
    next.effective_human_attention = 'critical'
  } else if (decoded.readiness === 'ready') {
    next.think_at = ''
    next.think_by = ''
    next.easy_at = stamp
    next.easy_by = OPERATOR_ACTOR
    next.effective_human_attention = undefined
    if (next.assessment) next.assessment = { ...next.assessment, clarity: 'clear' }
  } else if (decoded.readiness === 'needs_answer') {
    next.think_at = ''
    next.think_by = ''
    next.easy_at = ''
    next.easy_by = ''
    next.effective_human_attention = undefined
    next.assessment = {
      seq: (next.assessment?.seq ?? 0) + 1,
      complexity: next.assessment?.complexity ?? '',
      complexity_by: next.assessment?.complexity_by ?? '',
      clarity: 'needs_answer',
      clarity_by: OPERATOR_ACTOR,
      user_impact: next.assessment?.user_impact ?? '',
      user_impact_by: next.assessment?.user_impact_by ?? '',
      human_attention: next.assessment?.human_attention ?? '',
      human_attention_by: next.assessment?.human_attention_by ?? '',
    }
  }
  const move = layer === 'agent' ? agentMoveForDrop(task, decoded) : null
  if (move) {
    const prev = next.agent_state
    const ball = defaultBallForMove(move.agent_status, move.agent_substage)
    const nextState: TaskAgentStateView = {
      seq: (prev?.seq ?? 0) + 1,
      agent_status: move.agent_status,
      agent_substage: move.agent_substage,
      transition_kind: 'move',
      reason: 'Moved on Agent board',
      owner_agent: prev?.owner_agent ?? '',
      role: prev?.role ?? '',
      ball,
      waiting_on: ball === 'operator' ? prev?.waiting_on ?? '' : '',
      worktree: prev?.worktree ?? '',
      branch: prev?.branch ?? '',
      sha: prev?.sha ?? '',
      next_step: prev?.next_step ?? '',
      goal_check: prev?.goal_check ?? '',
      submission_id: prev?.submission_id ?? '',
      note_id: prev?.note_id ?? '',
      note_version: prev?.note_version ?? 0,
      at: stamp,
    }
    next.agent_state = nextState
  }
  return next
}

/**
 * What a drop writes past the task's own fields. A refusal of any of them is
 * thrown to the caller, which tells the operator and reads the board again:
 * a card must not stay drawn where the server did not put it.
 */
export async function runExtraDropWrites(
  task: TaskRow,
  decoded: DecodedDropTarget,
  layer: BoardLayer,
): Promise<void> {
  const id = encodeURIComponent(task.id)
  if (decoded.readiness === 'ready') {
    await postJson(`/api/tasks/${id}/easy`, { marked: true, actor: OPERATOR_ACTOR })
    if (task.assessment?.clarity === 'needs_answer' || task.assessment?.clarity === 'ambiguous') {
      await postJson(`/api/tasks/${id}/assess`, {
        request_id: `ui-ready-${task.id}-${Date.now()}`,
        clarity: 'clear',
        comment: 'Moved to Ready on board',
        actor: OPERATOR_ACTOR,
      })
    }
  } else if (decoded.readiness === 'think') {
    if (task.easy_at) {
      await postJson(`/api/tasks/${id}/easy`, { marked: false, actor: OPERATOR_ACTOR })
    }
  } else if (decoded.readiness === 'needs_answer') {
    if (task.easy_at) {
      await postJson(`/api/tasks/${id}/easy`, { marked: false, actor: OPERATOR_ACTOR })
    }
    await postJson(`/api/tasks/${id}/assess`, {
      request_id: `ui-clar-${task.id}-${Date.now()}`,
      clarity: 'needs_answer',
      comment: 'Moved to Needs answer on board',
      actor: OPERATOR_ACTOR,
    })
  }

  const move = layer === 'agent' ? agentMoveForDrop(task, decoded) : null
  if (move) {
    // Into Review no ball is named: the server gives it to the operator and
    // keeps the open submission with its questions and leftovers. A named
    // ball there reads as a new question and starts a new submission.
    const ball = move.agent_status === 'review' ? {} : { ball: defaultBallForMove(move.agent_status, move.agent_substage) }
    try {
      await postJson(`/api/tasks/${id}/agent-move`, {
        request_id: `ui-move-${task.id}-${Date.now()}`,
        agent_status: move.agent_status,
        agent_substage: move.agent_substage,
        ...ball,
        reason: 'Moved on Agent board',
        actor: OPERATOR_ACTOR,
      })
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        await postJson(`/api/tasks/${id}/update`, {
          status: decoded.macroStatus,
          actor: OPERATOR_ACTOR,
        })
      } else {
        throw err
      }
    }
  }
}

export function buildUpdateBodyForDrop(
  task: TaskRow,
  decoded: DecodedDropTarget,
  layer: BoardLayer,
  extra: Record<string, unknown> = {},
): Record<string, unknown> {
  const body: Record<string, unknown> = { ...extra }
  if (layer === 'my' && normalizeStatus(task.status) !== decoded.macroStatus) {
    body.status = decoded.macroStatus
  }
  if (decoded.priority && task.priority !== decoded.priority) {
    body.priority = decoded.priority
  }
  if (decoded.readiness === 'think') {
    body.think = true
  } else if (decoded.readiness && task.think_at) {
    body.think = false
  }
  return body
}

export function boardDrops({
  tasks, setTasks, columnKeyOf, today, sorts, setPendingDrop, setArchived, moveSelection, setRefreshTick,
  layer = 'my',
}: {
  tasks: TaskRow[]
  setTasks: (u: TaskRow[] | ((cur: TaskRow[]) => TaskRow[])) => void
  columnKeyOf: (t: TaskRow) => string
  today: string
  sorts: Record<string, SortMode>
  setPendingDrop: (d: PendingDrop | null) => void
  setArchived: (ids: string[], on: boolean) => Promise<void>
  moveSelection: (targetStatus: string, targetLane?: LaneTarget, beforeTaskId?: string | null) => Promise<void>
  setRefreshTick: Dispatch<SetStateAction<number>>
  layer?: BoardLayer
}) {
  const persistDrop = async (task: TaskRow, decoded: DecodedDropTarget, updateBody: Record<string, unknown>) => {
    try {
      if (Object.keys(updateBody).length > 0) {
        await postJson(`/api/tasks/${encodeURIComponent(task.id)}/update`, { ...updateBody, actor: OPERATOR_ACTOR })
      }
      await runExtraDropWrites(task, decoded, layer)
      // A small delay lets the backend watchdog + view rebuild settle before
      // the refetch, avoiding a race where the refetch reads a stale cache.
      setTimeout(() => setRefreshTick((t) => t + 1), BOARD_REBUILD_REFETCH_DELAY_MS)
    } catch (e) {
      toast.error(t('Could not save the task'), { description: String((e as Error)?.message ?? e) })
      setRefreshTick((t) => t + 1)
    }
  }

  /**
   * Move every task of one column (optionally one lane of it) to another
   * column in a single gesture — the "agent finished the batch" move.
   * Optimistic, with rollback and one toast summarising the outcome.
   */
  const handleBulkMove = async (
    sourceStatus: string,
    targetStatus: string,
    sourceLane?: LaneTarget,
    targetLane?: LaneTarget,
    /** Only the cards planned for today — the Today lane's own batch. */
    onlyToday?: boolean,
  ) => {
    if (sourceStatus === targetStatus && !sourceLane && !targetLane) return
    const moving = tasks.filter(
      (t) =>
        columnKeyOf(t) === sourceStatus &&
        taskInLane(t, sourceLane) && taskInLaneProject(t, targetLane) &&
        (sourceStatus !== targetStatus || !taskInLane(t, targetLane)) &&
        (!onlyToday || isToday(t, today)),
    )
    if (moving.length === 0) return

    const decoded = parseDropTarget(targetStatus, layer)
    const stamp = localStamp()
    const ids = new Set(moving.map((t) => t.id))
    const laneUpdate = laneWrite(targetLane)
    const prevTasks = tasks
    setTasks((prev) =>
      prev.map((t) => {
        if (!ids.has(t.id)) return t
        const base: Partial<TaskRow> = {
          ...(layer === 'my' ? { status: decoded.macroStatus } : {}),
          ...laneUpdate,
        }
        return optimisticTaskPatch(t, decoded, layer, base, stamp)
      }),
    )

    const results = await Promise.allSettled(
      moving.map(async (t) => {
        const body = buildUpdateBodyForDrop(t, decoded, layer, {
          ...(layer === 'my' ? { status: decoded.macroStatus } : {}),
          ...laneUpdate,
        })
        if (Object.keys(body).length > 0) {
          await postJson(`/api/tasks/${encodeURIComponent(t.id)}/update`, { ...body, actor: OPERATOR_ACTOR })
        }
        await runExtraDropWrites(t, decoded, layer)
      }),
    )
    const failed = results.filter((r) => r.status === 'rejected').length
    if (failed > 0) {
      setTasks(putBack(prevTasks, ids))
      toast.error(t('Could not move the whole column'), {
        description: tn(moving.length, '{failed} of {n} task failed.', '{failed} of {n} tasks failed.', { failed }),
      })
    } else {
      toast.success(
        t('Moved {tasks} → {status}', { tasks: tn(moving.length, '{n} task', '{n} tasks'), status: decoded.macroStatus }),
      )
    }
    setRefreshTick((n) => n + 1)
  }

  const handleDrop = (
    draggedId: string,
    targetStatus: string,
    targetLane?: LaneTarget,
    beforeTaskId?: string | null,
    force = false,
  ) => {
    if (!draggedId) return
    // Any selected card was dragged: the whole selection travels.
    if (draggedId === SELECTION) {
      void moveSelection(targetStatus, targetLane, beforeTaskId)
      return
    }
    // A whole column was dragged by its bulk handle.
    const bulk = parseBulk(draggedId)
    if (bulk) {
      if (targetStatus === ARCHIVE) {
        const ids = tasks
          .filter((t) => !t.archived_at && columnKeyOf(t) === bulk.status && taskInLane(t, bulk.lane) && taskInLaneProject(t, targetLane))
          .filter((t) => !bulk.onlyToday || isToday(t, today))
          .map((t) => t.id)
        if (ids.length) void setArchived(ids, true)
        return
      }
      void handleBulkMove(
        bulk.status,
        targetStatus,
        bulk.lane || undefined,
        targetLane,
        bulk.onlyToday,
      )
      return
    }
    const task = tasks.find((t) => t.id === draggedId)
    if (!task || !taskInLaneProject(task, targetLane)) return
    // Dropped on the archive strip: archive (a no-op if it already is).
    if (targetStatus === ARCHIVE) {
      if (!task.archived_at) void setArchived([task.id], true)
      return
    }
    const sortCol = sortKeyForColumn(targetStatus)
    // A drop into a sorted view would not stick where it lands — pause and
    // ask: back to manual, adopt this order as manual, or cancel.
    if (!force && targetStatus !== ARCHIVE && (sorts[sortCol] ?? 'manual') !== 'manual') {
      setPendingDrop({ draggedId, targetStatus, targetLane, beforeTaskId })
      return
    }
    // An archived card dragged back onto the board: restore, then move.
    if (task.archived_at) void setArchived([task.id], false)

    // Column-mates (in target status + optional lane) sorted by position.
    const inTarget = tasks
      .filter((t) => t.id !== draggedId)
      .filter((t) => columnKeyOf(t) === targetStatus)
      .filter((t) => taskInLane(t, targetLane))
      .sort((a, b) => posOf(a) - posOf(b))

    const slot = beforeTaskId ? inTarget.findIndex((t) => t.id === beforeTaskId) : -1
    const idx = slot === -1 ? inTarget.length : slot
    const above = idx === 0 ? 0 : posOf(inTarget[idx - 1]!)
    const at = idx < inTarget.length ? posOf(inTarget[idx]!) : above + 20
    let newPos: number
    let renumber: Array<{ id: string; position: number }> = []
    if (Number.isFinite(above) && Number.isFinite(at) && at - above >= 2) {
      newPos = Math.floor((above + at) / 2)
    } else {
      const order = [...inTarget.slice(0, idx), task, ...inTarget.slice(idx)]
      renumber = order.map((t, i) => ({ id: t.id, position: (i + 1) * 10 }))
        .filter((w) => w.id !== draggedId && posOf(order[w.position / 10 - 1]!) !== w.position)
      newPos = (idx + 1) * 10
    }

    const decoded = parseDropTarget(targetStatus, layer)
    const lanePatch = targetLane && !taskInLane(task, targetLane) ? laneWrite(targetLane) : {}
    const updateBody = buildUpdateBodyForDrop(task, decoded, layer, {
      position: String(newPos),
      ...lanePatch,
    })
    const stamp = localStamp()
    const baseOptimistic: Partial<TaskRow> = {
      position: String(newPos),
      ...(layer === 'my' && normalizeStatus(task.status) !== decoded.macroStatus ? { status: decoded.macroStatus } : {}),
      ...lanePatch,
    }

    const moved = new Map(renumber.map((w) => [w.id, String(w.position)]))
    setTasks((prev) => prev.map((t) => (
      t.id === draggedId
        ? optimisticTaskPatch(t, decoded, layer, baseOptimistic, stamp)
        : moved.has(t.id) ? { ...t, position: moved.get(t.id)! } : t
    )))
    if (renumber.length) {
      void writeOrder(renumber, postJson).then((lost) => {
        if (lost) {
          toast.error(t('Could not save the order'), { description: tn(lost, '{n} card did not save.', '{n} cards did not save.') })
          setRefreshTick((n) => n + 1)
        }
      })
    }
    void persistDrop(task, decoded, updateBody)
  }

  return { handleBulkMove, handleDrop }
}
