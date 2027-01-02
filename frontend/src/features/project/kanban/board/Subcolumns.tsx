/**
 * Fractal subcolumn headers, the second-layer card indicator (dot + mono
 * owner·role), the From agents attention split, the attention dividers of
 * the Review subcolumns and the looping Review height-limited footer. Shared by ColumnsGrid and LanesGrid.
 */

import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ChevronDown, ChevronRight, Columns3, Minimize2 } from 'lucide-react'
import { t } from '../../../../i18n/scope/project'
import { bulkPayload } from '../model'
import type { SortMode, TaskRow } from '../model'
import {
  agentMacroStageOf,
  partitionFromAgents,
  secondLayerMark,
  sortKeyForColumn,
  subtasksOf,
  type BoardLayer,
  type FractalColumn,
  type TodoAxis,
} from '../fourD'
import { BatchTools, ColumnActions } from './controls'
import { requestTaskWindowTab } from './initialTab'

const EXPAND_ICON_PX = 11
const CHEVRON_ICON_PX = 10

export function columnBorderClass(className?: string, swimLanes = false): string {
  const bang = swimLanes ? '!' : ''
  if (className === 'state-doing') return `${bang}border-b-brand`
  if (className === 'state-done') return `${bang}border-b-status-green`
  if (className === 'state-review') return `${bang}border-b-status-purple`
  if (className === 'state-todo') return `${bang}border-b-status-amber`
  return 'border-border-default'
}

/**
 * The dot (and the owner·role caption) of the other layer. With `onOpen` it
 * is a button of its own: it opens the task window on Review when the task
 * waits on the operator, on Task Thread otherwise; the card around it
 * still opens Task card.
 */
export function SecondLayerBadge({
  task, layer, onOpen,
}: {
  task: TaskRow
  layer: BoardLayer
  onOpen?: (task: TaskRow) => void
}) {
  const mark = secondLayerMark(task, layer)
  if (!mark) return null
  const dot = (
    <>
      <span
        aria-hidden
        className="h-8 w-8 rounded-pill shrink-0"
        style={{ backgroundColor: mark.color }}
      />
      {mark.mono && (
        <span className="text-10 font-mono text-secondary truncate leading-none">
          {mark.mono}
        </span>
      )}
    </>
  )
  const box = 'inline-flex items-center gap-4 shrink-0 max-w-[164px] pt-2'
  if (!onOpen) {
    return <span data-layer-dot={mark.tone} title={mark.tooltip} className={box}>{dot}</span>
  }
  const tab = agentMacroStageOf(task) === 'review' ? 'review' : 'history'
  const action = tab === 'review' ? t('Open the review') : t('Open the Task Thread')
  return (
    <button
      type="button"
      data-layer-dot={mark.tone}
      data-opens-tab={tab}
      aria-label={`${action}: ${task.title ?? task.id}`}
      title={`${mark.tooltip}\n${action}`}
      onClick={(e) => {
        e.stopPropagation()
        requestTaskWindowTab(task.id, tab)
        onOpen(task)
      }}
      className={`${box} rounded-input cursor-pointer hover:bg-hover`}
    >
      {dot}
    </button>
  )
}

/** How far the task's subtasks are: "2/3" beside the other layer's dot. */
export function SubtasksBadge({ task }: { task: TaskRow }) {
  const subtasks = subtasksOf(task)
  if (!subtasks) return null
  return (
    <span data-subtasks className="shrink-0 pt-2 text-10 font-mono text-secondary tabular leading-none"
      title={t('Subtasks: {done} of {total} done, {active} in work', { ...subtasks })}>
      {subtasks.done}/{subtasks.total}
    </span>
  )
}

/** The attention level a run of cards in a Review subcolumn starts with. */
export function AttentionDivider({ level, n }: { level: 'critical' | 'may_need' | 'internal'; n: number }) {
  const label = level === 'critical' ? 'Critical' : level === 'may_need' ? 'May need attention' : 'Internal'
  return (
    <div
      data-attention-divider={level}
      className={`flex items-center gap-4 pt-2 text-10 font-mono uppercase tracking-wide ${
        level === 'critical' ? 'text-primary font-semibold' : 'text-tertiary'
      }`}
    >
      <span>{label}</span>
      <span className="text-tertiary font-normal">{n}</span>
    </div>
  )
}

export function FractalColumnHeader({
  col,
  items,
  copyMode,
  batchLabel,
  sorts,
  setSort,
  onAdd,
  onToggleSubcolumns,
  todoAxis,
  onTodoAxis,
}: {
  col: FractalColumn
  items: TaskRow[]
  copyMode: boolean
  batchLabel?: string
  sorts: Record<string, SortMode>
  setSort: (col: string, mode: SortMode) => void
  onAdd: () => void
  onToggleSubcolumns: (macroKey: string) => void
  todoAxis: TodoAxis
  onTodoAxis: (axis: TodoAxis) => void
}) {
  const sortCol = sortKeyForColumn(col.key)
  const sortMode = (sorts[sortCol] ?? 'manual') as SortMode
  const parentTitle = col.macroLabel ?? col.label

  return (
    <div className="flex flex-col gap-3 w-full min-w-0">
      {col.expanded && (
        <div className="flex items-center gap-4 min-h-[18px] text-10 font-mono text-tertiary">
          {col.groupStart ? (
            <>
              <span className="uppercase tracking-wide font-semibold text-secondary">
                {parentTitle}
              </span>
              {col.macroKey === 'todo' && (
                <span
                  role="group"
                  aria-label={t('To do split')}
                  className="inline-flex items-center rounded-pill border border-border-default bg-surface p-1 gap-1 normal-case"
                >
                  {(['queue', 'readiness'] as const).map((ax) => (
                    <button
                      key={ax}
                      type="button"
                      aria-pressed={todoAxis === ax}
                      onClick={() => onTodoAxis(ax)}
                      className={`px-6 py-1 rounded-pill text-10 font-mono transition-colors ${
                        todoAxis === ax
                          ? 'bg-brand/16 text-brand font-semibold'
                          : 'text-tertiary hover:text-primary'
                      }`}
                    >
                      {ax === 'queue' ? 'Queue' : 'Readiness'}
                    </button>
                  ))}
                </span>
              )}
            </>
          ) : (
            <span className="uppercase tracking-wide opacity-60">{parentTitle}</span>
          )}
          {col.groupEnd && (
            <button
              type="button"
              onClick={() => onToggleSubcolumns(col.macroKey)}
              aria-expanded={true}
              aria-label={`Collapse ${parentTitle} subcolumns`}
              title={t('Collapse subcolumns')}
              className="ml-auto h-16 px-4 inline-flex items-center gap-2 rounded-input text-tertiary hover:text-primary hover:bg-hover"
            >
              <Minimize2 size={EXPAND_ICON_PX} aria-hidden />
            </button>
          )}
        </div>
      )}

      <div className="flex items-baseline gap-6 flex-wrap min-w-0">
        <span className="text-11 uppercase tracking-wide font-mono text-primary font-bold truncate">
          {col.expanded ? col.subLabel : col.label}
        </span>
        {col.directionHint && (
          <span className="text-10 font-mono text-tertiary normal-case shrink-0">
            {col.directionHint}
          </span>
        )}
        <span className="text-10 text-tertiary font-mono">{items.length}</span>
        {copyMode && items.length > 0 && (
          <BatchTools
            items={items}
            label={batchLabel ?? col.label}
            dragPayload={bulkPayload(col.key)}
          />
        )}
        <span className="ml-auto inline-flex items-center gap-2">
          {col.expandable && !col.expanded && (
            <button
              type="button"
              onClick={() => onToggleSubcolumns(col.macroKey)}
              aria-expanded={false}
              aria-label={`Expand ${col.label} subcolumns`}
              title={t('Expand subcolumns')}
              className="h-16 w-16 inline-flex items-center justify-center rounded-input text-tertiary hover:text-primary hover:bg-hover"
            >
              <Columns3 size={EXPAND_ICON_PX} aria-hidden />
            </button>
          )}
          <ColumnActions
            label={col.label}
            mode={sortMode}
            onSort={(mode) => setSort(sortCol, mode)}
            onAdd={onAdd}
            inline
          />
        </span>
      </div>
    </div>
  )
}

export function FromAgentsGroups({
  items,
  renderCard,
}: {
  items: TaskRow[]
  renderCard: (task: TaskRow) => ReactNode
}) {
  const [quietOpen, setQuietOpen] = useState(false)
  const { critical, mayNeed } = partitionFromAgents(items)

  return (
    <div className="flex flex-col gap-4">
      {critical.length > 0 && (
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-4 text-10 font-mono uppercase tracking-wide text-primary font-semibold">
            <span>Critical</span>
            <span className="text-tertiary">{critical.length}</span>
          </div>
          {critical.map(renderCard)}
        </div>
      )}
      {mayNeed.length > 0 && (
        <div className="flex flex-col gap-2">
          <button
            type="button"
            aria-expanded={quietOpen || critical.length === 0}
            onClick={() => setQuietOpen((v) => !v)}
            className="flex items-center gap-4 text-10 font-mono text-tertiary hover:text-primary text-left py-1"
          >
            {quietOpen || critical.length === 0
              ? <ChevronDown size={CHEVRON_ICON_PX} aria-hidden />
              : <ChevronRight size={CHEVRON_ICON_PX} aria-hidden />}
            <span>May need attention</span>
            <span>· {mayNeed.length}</span>
          </button>
          {(quietOpen || critical.length === 0) && mayNeed.map(renderCard)}
        </div>
      )}
    </div>
  )
}

export function CollapsedReviewFooter({
  totalItemsCount,
  hiddenReadyCount,
  totalReadyCount,
  reviewExpanded,
  onToggleReviewExpanded,
  handoverTo,
}: {
  totalItemsCount: number
  hiddenReadyCount: number
  totalReadyCount: number
  reviewExpanded: boolean
  onToggleReviewExpanded: () => void
  handoverTo: string
}) {
  if (totalItemsCount === 0 && !reviewExpanded) return null
  return (
    <div className="flex items-center justify-between gap-6 pt-2 border-t border-border-subtle text-11 font-mono">
      {(hiddenReadyCount > 0 || reviewExpanded) ? (
        <button
          type="button"
          onClick={onToggleReviewExpanded}
          className="text-tertiary hover:text-brand text-left py-1"
        >
          {hiddenReadyCount > 0
            ? t('+ {n} to accept · show all', { n: hiddenReadyCount })
            : t('− compact to accept')}
        </button>
      ) : totalReadyCount > 0 ? (
        <span className="text-10 text-tertiary">
          {t('To accept · {n}', { n: totalReadyCount })}
        </span>
      ) : (
        <span />
      )}
      <Link
        to={handoverTo}
        className="text-10 text-brand hover:text-brand-hover shrink-0"
      >
        {t('Control Center →')}
      </Link>
    </div>
  )
}
