/**
 * Shift-click gathers cards into a selection — in the order clicked, so
 * grouping can build a queue that reads the way you picked it. The
 * selection is momentary: Escape drops it, and so does acting on it.
 */

import { useCallback, useEffect, useState } from 'react'
import { toast } from '../../../../components/primitives'
import {
  laneUpdate as laneWrite,
  agentMoveForDrop,
  parseDropTarget,
  taskInLane,
  taskInLaneProject,
  taskLaneName,
  type BoardLayer,
  type LaneTarget,
} from '../model'
import type { TaskRow } from '../model'
import { posOf, runExtraDropWrites } from './drops'
import { ARCHIVE } from './model'
import type { Patch } from './writes'
import { t, tn } from '../../../../i18n/scope/project'

function laneBeforeEdit(task: TaskRow) {
  if (!taskLaneName(task)) return { assignee: '', lane: '' }
  return { assignee: String(task.assignee || ''), lane: String(task.lane || '') }
}

export function useSelection({
  tasks, today, columnKeyOf, patchMany, setArchived, layer = 'my', refresh,
}: {
  tasks: TaskRow[]
  today: string
  columnKeyOf: (t: TaskRow) => string
  patchMany: (rows: Patch[]) => Promise<number>
  setArchived: (ids: string[], on: boolean) => Promise<void>
  layer?: BoardLayer
  /** Ask the board's queries again: after writes this hook makes past `patchMany`. */
  refresh?: () => void
}) {
  const [selection, setSelection] = useState<string[]>([])
  // Stable: cards get this directly, and they are memoized on their props.
  const toggleSelect = useCallback((id: string) => setSelection((cur) =>
    cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]), [])
  const clear = () => setSelection([])
  const selectedTasks = selection
    .map((id) => tasks.find((t) => t.id === id))
    .filter((t): t is TaskRow => !!t)
  useEffect(() => {
    if (selection.length === 0) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setSelection([]) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [selection.length])

  /** Group the selection into one queue, in the order it was picked. The
   *  first card decides where the queue lives; the rest join its column. */
  const groupSelection = async () => {
    if (selectedTasks.length < 2) return
    const first = selectedTasks[0]!
    const rest = selectedTasks.slice(1)
    const stackId = first.stack_id || first.id
    const base = Number(first.position) || 0
    const before = selectedTasks.map((t) => ({ id: t.id, patch: {
      stack_id: t.stack_id || '', status: String(t.status || ''),
      ...laneBeforeEdit(t),
      position: String(Number(t.position) || 0),
    } }))
    const writes: Patch[] = [
      ...(first.stack_id ? [] : [{ id: first.id, patch: { stack_id: stackId } }]),
      ...rest.map((t, i) => ({ id: t.id, patch: {
        stack_id: stackId,
        status: String(first.status || ''),
        assignee: taskLaneName(first),
        lane: taskLaneName(first),
        position: String(base + i + 1),
      } })),
    ]
    const n = selectedTasks.length
    const headline = String(first.title ?? '').slice(0, 32)
    setSelection([])
    if (await patchMany(writes)) return
    toast.success(t('Grouped {n} into a queue behind “{headline}”', { n, headline }), {
      action: { label: t('Undo'), onClick: () => void patchMany(before) },
    })
  }
  /**
   * The selection, dropped somewhere: everything goes to that column (and
   * lane), keeping the order it was picked. Landing on a card puts the set
   * just before it; landing on the column appends.
   */
  const moveSelection = async (targetStatus: string, targetLane?: LaneTarget, beforeTaskId?: string | null) => {
    if (selectedTasks.length === 0) return
    if (targetStatus === ARCHIVE) {
      const ids = selectedTasks.filter((t) => !t.archived_at && taskInLaneProject(t, targetLane)).map((t) => t.id)
      setSelection([])
      if (ids.length) void setArchived(ids, true)
      return
    }
    const moving = selectedTasks.filter((t) => taskInLaneProject(t, targetLane))
    if (!moving.length) return
    const decoded = parseDropTarget(targetStatus, layer)
    const ids = new Set(moving.map((t) => t.id))
    // Column-mates by position, a card without one last (as the server sorts).
    const inTarget = tasks
      .filter((t) => !ids.has(t.id) && columnKeyOf(t) === targetStatus)
      .filter((t) => taskInLane(t, targetLane))
      .sort((a, b) => posOf(a) - posOf(b))
    const slot = beforeTaskId ? inTarget.findIndex((t) => t.id === beforeTaskId) : -1
    const idx = slot === -1 ? inTarget.length : slot
    const order = [...inTarget.slice(0, idx), ...moving, ...inTarget.slice(idx)]
    const laneUpdate = laneWrite(targetLane)
    const before = moving.map((t) => ({ id: t.id, patch: {
      ...(layer === 'my' ? { status: String(t.status || '') } : {}),
      ...(decoded.priority ? { priority: String(t.priority || '') } : {}),
      position: t.position == null ? '' : String(t.position),
      ...laneBeforeEdit(t),
    } }))
    const writes: Patch[] = order.flatMap((t, i) => {
      const position = String((i + 1) * 10)
      if (ids.has(t.id)) {
        const patch: Record<string, string> = {
          ...(layer === 'my' ? { status: decoded.macroStatus } : {}),
          ...(decoded.priority ? { priority: decoded.priority } : {}),
          // The operator's «think» mark, as a single dropped card sets it
          // (drops.ts buildUpdateBodyForDrop): on in Think, off in the
          // other readiness columns when the card carries it.
          ...(decoded.readiness === 'think' ? { think: 'yes' } : decoded.readiness && t.think_at ? { think: 'no' } : {}),
          position,
          ...laneUpdate,
        }
        return [{ id: t.id, patch }]
      }
      return posOf(t) === (i + 1) * 10 ? [] : [{ id: t.id, patch: { position } }]
    })
    const n = moving.length
    setSelection([])
    if (await patchMany(writes)) return
    // What a card's move writes past its fields: #easy and clarity for a
    // readiness column, the agent's state on Agent board.
    const further = moving.filter((t) => decoded.readiness || (layer === 'agent' && agentMoveForDrop(t, decoded)))
    if (further.length === 0) {
      // Only fields moved: Undo writes every one of them back.
      toast.success(t('{n} moved', { n }), {
        action: { label: t('Undo'), onClick: () => void patchMany(before) },
      })
      return
    }
    const results = await Promise.allSettled(further.map((t) => runExtraDropWrites(t, decoded, layer)))
    const refused = results.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
    refresh?.()
    if (refused.length) {
      toast.error(t('{failed} of {total} didn\'t save', { failed: refused.length, total: n }), {
        description: String((refused[0]!.reason as Error)?.message ?? refused[0]!.reason),
      })
    }
    // No Undo here: it would put the fields back and leave the agent's state,
    // #easy and clarity where the move put them.
    if (n > refused.length) toast.success(t('{n} moved', { n: n - refused.length }))
  }

  /** Plan the whole selection for today. */
  const todaySelection = async () => {
    const before = selectedTasks.map((t) => ({ id: t.id, patch: { today_on: t.today_on || '' } }))
    const rows = selectedTasks.map((t) => ({ id: t.id, patch: { today_on: today } }))
    setSelection([])
    if (await patchMany(rows)) return
    toast.success(tn(rows.length, '{n} task planned for today', '{n} tasks planned for today'), {
      action: { label: t('Undo'), onClick: () => void patchMany(before) },
    })
  }

  return { selection, toggleSelect, clear, selectedTasks, groupSelection, moveSelection, todaySelection }
}

export type Selection = ReturnType<typeof useSelection>
