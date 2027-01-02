/**
 * The 4D board's columns: which layer (My board | Agent board), which origin
 * filter on Agent board (All | Human | Agent), which layout view (Columns |
 * Swim lanes), fractal subcolumn expansion (collapsed by default) and the To do
 * split axis (Queue P1–P3 | Readiness), plus the tasks sorted into each column
 * and lane cell while keeping stack tails in their stack head's subcolumn.
 */

import { useCallback, useMemo, useState } from 'react'
import { useIntSetting, useStrSetting } from '../../../../lib/settings'
import {
  agentMacroStageOf,
  buildFractalColumns,
  buildStackHeadMap,
  doneVisibleLimit,
  effectiveAttentionOf,
  effectiveOriginOf,
  isToday,
  macroColumnsForLayer,
  myMacroStageOf,
  readStoredLayer,
  readStoredOriginFilter,
  readStoredTodoAxis,
  readStoredView,
  resolveFractalColumnKey,
  sortByAttention,
  sortKeyForColumn,
  sortTasks,
  storeLayer,
  storeOriginFilter,
  storeTodoAxis,
  storeView,
  taskLaneKey,
} from '../model'
import type { BoardLayer, KanbanView, OriginFilter, SortMode, TaskRow, TodoAxis } from '../model'
import { readRecord } from './prefs'
import { useKeyedPref } from '../../../../lib/uiPrefs'
import type { ByLaneCol } from './types'

/** The open-state key of the archive column among the strips. */
const ARCHIVE_STRIP = '__archive__'
const DEFAULT_DONE_VISIBLE_COUNT = 5

export function useBoardColumns({
  boardKey, tasks, todayTasks, today, statusSince, sprintFilter, onlyRemembered, onlyToday, onlyThink = false, onlyEasy = false,
}: {
  boardKey: string
  tasks: TaskRow[]
  todayTasks: TaskRow[]
  today: string
  statusSince: Record<string, string>
  sprintFilter: string | null
  onlyRemembered: boolean
  onlyToday: boolean
  /** Only the tasks the operator marked «think». */
  onlyThink?: boolean
  onlyEasy?: boolean
}) {
  const [rawView, setView] = useKeyedPref<KanbanView>(boardKey, readStoredView, storeView)
  // The dead 5-column `workflow` view is retired on the board: old stored values render as Columns.
  const view: KanbanView = rawView === 'lanes' ? 'lanes' : 'classic'

  const [layer, setLayer] = useKeyedPref<BoardLayer>(boardKey, readStoredLayer, storeLayer)
  const [originFilter, setOriginFilter] = useKeyedPref<OriginFilter>(boardKey, readStoredOriginFilter, storeOriginFilter)
  const [todoAxis, setTodoAxis] = useKeyedPref<TodoAxis>(boardKey, readStoredTodoAxis, storeTodoAxis)

  // Fractal subcolumns always start collapsed so the board opens as 4 clean macro columns.
  const [expandedCols, setExpandedCols] = useState<Record<string, boolean>>({})
  const toggleExpandCol = useCallback((macroKey: string) => {
    setExpandedCols((cur) => ({ ...cur, [macroKey]: !cur[macroKey] }))
  }, [])

  // Sort views per macro column — display order only; manual positions stay the truth.
  const [sorts, setSorts] = useKeyedPref(`sp-kanban-sort:${boardKey}`, readRecord<SortMode>)
  const setSort = (col: string, mode: SortMode) => setSorts({ ...sorts, [sortKeyForColumn(col)]: mode })

  const [hiddenCols, setHiddenCols] = useKeyedPref(`sp-kanban-cols:${boardKey}`, readRecord<boolean>)
  const setColHidden = (key: string, hidden: boolean) => {
    const next = { ...hiddenCols, [key]: hidden }
    if (!hidden) delete next[key]
    setHiddenCols(next)
  }
  const [openStrips, setOpenStrips] = useKeyedPref(`sp-kanban-strips:${boardKey}`, readRecord<boolean>)
  const toggleStrip = (key: string) => setOpenStrips({ ...openStrips, [key]: !openStrips[key] })

  const allColumns = useMemo(() => macroColumnsForLayer(layer), [layer])
  const columns = useMemo(
    () => buildFractalColumns({ layer, hiddenCols, expandedCols, todoAxis }),
    [layer, hiddenCols, expandedCols, todoAxis],
  )
  const visibleMacroKeys = useMemo(
    () => new Set(allColumns.filter((c) => !hiddenCols[c.key]).map((c) => c.key)),
    [allColumns, hiddenCols],
  )
  const stackHeads = useMemo(() => buildStackHeadMap(tasks, layer), [tasks, layer])

  /** Column or subcolumn key a task lands in (`''` when excluded from My board). */
  const columnKeyOf = useMemo(() => {
    return (t: TaskRow): string =>
      resolveFractalColumnKey(t, { layer, visibleMacroKeys, expandedCols, todoAxis, stackHeads }) ?? ''
  }, [layer, visibleMacroKeys, expandedCols, todoAxis, stackHeads])

  const showArchived = !!openStrips[ARCHIVE_STRIP]
  const toggleArchived = () => toggleStrip(ARCHIVE_STRIP)
  const showArchiveCol = !hiddenCols[ARCHIVE_STRIP]
  const archivedTasks = useMemo(() => tasks.filter((t) => t.archived_at
    // An agent's internal subtask has no card of its own on My board, archived or not.
    && !(layer === 'my' && t.part_of && effectiveOriginOf(t) === 'agent' && effectiveAttentionOf(t) === 'internal')), [tasks, layer])
  const archivedN = archivedTasks.length

  const internalCount = useMemo(
    () => tasks.filter((t) => !t.archived_at && effectiveOriginOf(t) === 'agent' && effectiveAttentionOf(t) === 'internal').length,
    [tasks],
  )

  const tasksByStatus = useMemo(() => {
    const map: Record<string, TaskRow[]> = {}
    for (const col of columns) map[col.key] = []
    const hiddenMacros = new Set(allColumns.filter((c) => hiddenCols[c.key]).map((c) => c.key))
    for (const t of tasks) {
      if (t.archived_at) continue
      const macro = layer === 'agent' ? agentMacroStageOf(t) : myMacroStageOf(t)
      if (!macro) continue
      if (hiddenMacros.has(macro)) continue
      if (layer === 'agent' && originFilter !== 'all' && effectiveOriginOf(t) !== originFilter) continue
      if (sprintFilter === 'none' && (t.sprint_id ?? '')) continue
      if (sprintFilter && sprintFilter !== 'none' && t.sprint_id !== sprintFilter) continue
      if (onlyRemembered && t.remember !== 'yes') continue
      if (onlyToday && !isToday(t, today)) continue
      if (onlyThink && !t.think_at) continue
      if (onlyEasy && !t.easy_at) continue
      const colKey = columnKeyOf(t)
      if (colKey) map[colKey]?.push(t)
    }
    for (const col of columns) {
      const mode = (sorts[sortKeyForColumn(col.key)] ?? 'manual') as SortMode
      if (mode !== 'manual') map[col.key] = sortTasks(map[col.key]!, mode, statusSince)
      // Agent board Review, in the hand-made order: what needs the operator
      // most comes first, and each attention level keeps its manual order.
      else if (layer === 'agent' && col.macroKey === 'review') map[col.key] = sortByAttention(map[col.key]!)
    }
    return map
  }, [
    tasks, columns, allColumns, hiddenCols, layer, originFilter,
    columnKeyOf, sorts, statusSince, sprintFilter,
    onlyRemembered, onlyToday, onlyThink, onlyEasy, today,
  ])

  const byLaneCol = useMemo((): ByLaneCol => {
    const cells = new Map<string, TaskRow[]>()
    const laneN = new Map<string, number>()
    const todayCols = new Map<string, TaskRow[]>()
    const add = (map: Map<string, TaskRow[]>, k: string, t: TaskRow) => {
      const cell = map.get(k)
      if (cell) cell.push(t)
      else map.set(k, [t])
    }
    for (const col of columns) {
      for (const t of tasksByStatus[col.key] ?? []) add(cells, `${taskLaneKey(t)}\n${col.key}`, t)
    }
    for (const t of tasks) laneN.set(taskLaneKey(t), (laneN.get(taskLaneKey(t)) ?? 0) + 1)
    for (const t of todayTasks) {
      if (layer === 'agent' && originFilter !== 'all' && effectiveOriginOf(t) !== originFilter) continue
      const colKey = columnKeyOf(t)
      if (colKey) add(todayCols, colKey, t)
    }
    return { cells, laneN, todayCols }
  }, [columns, tasksByStatus, tasks, todayTasks, columnKeyOf, layer, originFilter])

  const [doneExpanded, setDoneExpanded] = useState(false)
  const [reviewExpanded, setReviewExpanded] = useState(false)
  const doneMode = useStrSetting('tasks.done_visible', 'match')
  const doneFixed = useIntSetting('tasks.done_visible_count', DEFAULT_DONE_VISIBLE_COUNT)

  const doneLimit = useMemo(
    () =>
      doneVisibleLimit(
        doneMode,
        doneFixed,
        columns
          .filter((c) => c.macroKey !== 'done')
          .map((c) => (tasksByStatus[c.key] ?? []).length),
        doneExpanded,
      ),
    [doneExpanded, doneMode, doneFixed, columns, tasksByStatus],
  )

  const reviewLimit = useMemo(
    () =>
      doneVisibleLimit(
        doneMode,
        doneFixed,
        columns
          .filter((c) => c.macroKey !== 'review' && c.macroKey !== 'done')
          .map((c) => (tasksByStatus[c.key] ?? []).length),
        reviewExpanded,
      ),
    [reviewExpanded, doneMode, doneFixed, columns, tasksByStatus],
  )

  return {
    view, setView,
    layer, setLayer,
    originFilter, setOriginFilter,
    todoAxis, setTodoAxis,
    expandedCols, toggleExpandCol,
    internalCount,
    sorts, setSort, hiddenCols, setColHidden, openStrips, toggleStrip,
    allColumns, columns, columnKeyOf,
    showArchived, toggleArchived, showArchiveCol, archivedTasks, archivedN,
    tasksByStatus, byLaneCol,
    doneLimit, doneExpanded, setDoneExpanded,
    reviewLimit, reviewExpanded, setReviewExpanded,
  }
}
