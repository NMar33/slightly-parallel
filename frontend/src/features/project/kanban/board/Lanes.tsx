/**
 * The swim-lane view: the lane label in the gutter (rename, delete, fold,
 * drag to reorder) and the lane × column grid the board renders.
 */

import { Fragment, useEffect, useState } from 'react'
import { ChevronDown, ChevronRight, ChevronsDownUp, ChevronsUpDown } from 'lucide-react'
import { Button } from '../../../../components/primitives'
import { LABEL } from '../../../promptlib/taskstyle'
import { STRIP_TONES, bulkPayload, foldStacks, isToday, taskLaneKey } from '../model'
import type { SortMode } from '../model'
import { TaskCard, StackCard, TodayCard } from './Card'
import { BatchTools, ColumnActions } from './controls'
import { KanbanColumnDropZone, TaskDropSlot } from './drag'
import { FoldCell, FoldHeader } from './folds'
import { ARCHIVE, EMPTY_ROWS } from './model'
import type { LanesGridProps } from './types'
import { t } from '../../../../i18n/scope/project'

/**
 * LaneLabel — swim-lane row header with inline rename + delete affordances.
 * Click the text to edit inline; Escape cancels; Enter saves.
 * Delete is disabled while the lane has tasks.
 */
const LANE_DRAG = '__sp_lane__:'

/**
 * A lane name in an 88px gutter. The rows are tall — a lane holds cards —
 * so the height is there to be used: the name wraps between words, and
 * the only thing that ever gets cut is a single word too long for the
 * column. Each word is its own box, so the ellipsis lands on that word
 * instead of on the whole name.
 */
function LaneName({ name }: { name: string }) {
  const words = name.split(/\s+/).filter(Boolean)
  return (
    <span className="flex flex-wrap items-baseline gap-x-4 leading-tight">
      {words.map((w, i) => (
        <span key={`${i}:${w}`} className="max-w-full truncate">{w}</span>
      ))}
    </span>
  )
}

function LaneLabel({
  name, rowKey, project, count, empty, collapsed, onToggle, onRename, onDelete, onDropLane, onPromote,
}: {
  name: string
  rowKey: string
  project?: string
  count: number
  empty: boolean
  collapsed: boolean
  onToggle: () => void
  onRename: (next: string) => void
  onDelete: () => void
  onDropLane: (draggedLane: string) => void
  onPromote?: () => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(name)
  const [over, setOver] = useState(false)
  useEffect(() => { setDraft(name) }, [name])

  const commit = () => {
    setEditing(false)
    if (draft.trim() && draft.trim() !== name) onRename(draft.trim())
  }

  /** The count and the delete affordance — they follow the name or the fold. */
  const meta = (
    <>
      <span className="text-tertiary opacity-70">{count}</span>
      {!onPromote && !empty && (
        <button
          type="button"
          onClick={onDelete}
          className={`opacity-0 group-hover:opacity-100 transition-opacity text-tertiary hover:text-error ${count > 0 ? 'cursor-not-allowed opacity-30!' : ''}`}
          title={count > 0 ? `${count} tasks. Move them first.` : t('Delete lane')}
          disabled={count > 0}
        >
          ×
        </button>
      )}
    </>
  )

  const fold = (
    <button
      type="button"
      onClick={onToggle}
      className={`inline-flex items-center gap-2 text-tertiary hover:text-primary normal-case tracking-normal ${collapsed ? 'shrink-0' : ''}`}
      aria-expanded={!collapsed}
      aria-label={collapsed ? `Expand lane ${name}` : `Collapse lane ${name}`}
      title={collapsed ? t('Expand lane') : t('Collapse lane')}
    >
      {collapsed ? <ChevronRight size={11} aria-hidden /> : <ChevronDown size={11} aria-hidden />}
    </button>
  )

  return (
    <div
      draggable={!editing}
      onDragStart={(e) => {
        e.dataTransfer.setData('text/plain', LANE_DRAG + rowKey)
        e.dataTransfer.effectAllowed = 'move'
      }}
      onDragOver={(e) => {
        if (!e.dataTransfer.types.includes('text/plain')) return
        e.preventDefault()
        if (!over) setOver(true)
      }}
      onDragLeave={(e) => {
        if (e.currentTarget.contains(e.relatedTarget as Node)) return
        setOver(false)
      }}
      onDrop={(e) => {
        setOver(false)
        const raw = e.dataTransfer.getData('text/plain')
        if (!raw.startsWith(LANE_DRAG)) return  // a task drop bubbles to its cell
        e.preventDefault()
        e.stopPropagation()
        onDropLane(raw.slice(LANE_DRAG.length))
      }}
      title={t('Drag to reorder lanes')}
      className={`${LABEL} px-4 border-r border-border-subtle group flex cursor-grab active:cursor-grabbing ${collapsed ? 'items-center gap-4 h-24' : 'flex-col justify-start gap-2 py-4'} ${over ? 'border-t-2 border-t-brand' : ''}`}
    >
    <div className="flex items-baseline gap-4 w-full min-w-0">
      {editing ? (
        <input
          autoFocus
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => {
            if (e.key === 'Enter') commit()
            if (e.key === 'Escape') { setDraft(name); setEditing(false) }
          }}
          className="bg-elevated text-primary border border-brand rounded-input px-4 py-1 text-11 font-mono w-full"
        />
      ) : (
        <>
          <button
            type="button"
            onClick={() => { if (!onPromote) setEditing(true) }}
            className={`text-left flex-1 min-w-0 hover:text-primary ${collapsed ? 'truncate' : ''}`}
            title={onPromote ? name : t('{name} · click to rename', { name })}
          >
            {/* Folded, the lane is one 24px line: the name stays on it and
                takes an ellipsis. Open, it may use as many lines as it needs. */}
            {collapsed ? name : <LaneName name={name} />}
          </button>
          {collapsed && meta}
        </>
      )}
    </div>
    {onPromote && (
      <Button variant="text" size="bare" onClick={onPromote}>{t('To board')}</Button>
    )}
    {project && <span className="truncate text-tertiary" title={project}>{project}</span>}
    {/* Open, the name owns the whole gutter and the numbers move down here
        beside the fold control; folded, everything sits on the one line. */}
    {collapsed ? fold : (
      <div className="flex items-center gap-4 self-start">
        {fold}
        {meta}
      </div>
    )}
    </div>
  )
}

function AgentLanesRow({ agentsOpen, toggleAgents, count }: {
  agentsOpen: boolean
  toggleAgents: () => void
  count: number
}) {
  return (
    <button type="button" aria-expanded={agentsOpen} onClick={toggleAgents}
      className="col-span-full flex items-center gap-4 rounded-input bg-elevated px-4 py-3 text-left font-mono text-11 text-secondary hover:text-primary">
      {agentsOpen ? <ChevronDown size={11} aria-hidden /> : <ChevronRight size={11} aria-hidden />}
      {t('Agents')}
      <span className="text-tertiary">{count}</span>
    </button>
  )
}

/**
 * The swim-lane view: column headers, the Today band, one row per lane and
 * the add-lane form, on one grid that also carries the links layer.
 */
export function LanesGrid(props: LanesGridProps) {
  const {
    gridRef, columns, openStrips, showArchiveCol, showArchived, tasksByStatus, toggleStrip,
    handleDrop, copyMode, sorts, setSort, setAddingStatus, archivedN, toggleArchived, todayTasks,
    byLaneCol, handleDropToday, linkProps, multi, axes, onCardToday, onCardEdit,
    onCardRelease, showDesc, today, selection, toggleSelect, tasks,
    archivedTasks, linksLayer, lanes, agentLanes, agentsOpen, toggleAgents, promoteLane,
    collapsedLanes, toggleLane, renameLane, deleteLane, moveLaneBefore, allCollapsed, collapseAll,
    addingLane, setAddingLane, laneDraft, setLaneDraft, commitAddLane, setAddingLaneTarget,
  } = props
  return (
    <div ref={gridRef}
      className="relative grid gap-4"
      style={{
        gridTemplateColumns: `88px ${columns.map((c) => (c.strip && !openStrips[c.key] ? '28px' : 'minmax(180px, 1fr)')).join(' ')}${showArchiveCol ? (showArchived ? ' minmax(180px, 1fr)' : ' 28px') : ''}`,
        minWidth: `${88 + columns.reduce((w, c) => w + (c.strip && !openStrips[c.key] ? 32 : 200), 0) + (showArchiveCol ? (showArchived ? 200 : 32) : 0)}px`,
      }}
    >
      {/* Column headers — the corner cell folds or unfolds every lane */}
      <div className="flex items-end pb-4 px-4">
        <Button
          variant="text"
          size="bare"
          onClick={collapseAll}
          title={allCollapsed ? t('Expand all lanes') : t('Collapse all lanes')}
          aria-label={allCollapsed ? t('Expand all lanes') : t('Collapse all lanes')}
        >
          {allCollapsed ? <ChevronsUpDown size={12} aria-hidden /> : <ChevronsDownUp size={12} aria-hidden />}
          {allCollapsed ? t('expand') : t('collapse')}
        </Button>
      </div>
      {columns.map((col) => (
        col.strip ? (
          <FoldHeader
            key={col.key}
            label={col.label}
            n={(tasksByStatus[col.key] ?? []).length}
            open={!!openStrips[col.key]}
            onToggle={() => toggleStrip(col.key)}
            tone={STRIP_TONES[col.key]}
          />
        ) : (
        /* Dropping on the header moves cards to this column and
           leaves each one in the lane it was already in — the cells
           below can only ever mean "this column *and* this lane". */
        <KanbanColumnDropZone
          key={col.key}
          onDropTask={(id) => handleDrop(id, col.key)}
          className={`text-11 uppercase tracking-wide font-mono px-6 pb-4 border-b-2 border-border-default ${col.className === 'state-doing' ? '!border-b-brand' : col.className === 'state-done' ? '!border-b-status-green' : col.className === 'state-review' ? '!border-b-status-purple' : col.className === 'state-todo' ? '!border-b-status-amber' : ''} flex items-baseline gap-6`}
          title={t("Drop here to move cards to {column} in their own lanes", { column: col.label })}
          hint={t('keeps lanes')}
        >
          <span>{col.label}</span>
          <span className="text-tertiary">
            {(tasksByStatus[col.key] ?? []).length}
          </span>
          {copyMode && (tasksByStatus[col.key] ?? []).length > 0 && (
            <BatchTools
              items={tasksByStatus[col.key] ?? []}
              label={t('{column} (every lane)', { column: col.label })}
              dragPayload={bulkPayload(col.key)}
            />
          )}
          <ColumnActions
            label={col.label}
            mode={(sorts[col.key] ?? 'manual') as SortMode}
            onSort={(mode) => setSort(col.key, mode)}
            onAdd={() => setAddingStatus(col.key)}
          />
        </KanbanColumnDropZone>
        )
      ))}
      {showArchiveCol && <FoldHeader label={t('Archived')} n={archivedN} open={showArchived} onToggle={toggleArchived} />}
      {/* The Today lane — the same tasks, seen a second time */}
      {todayTasks.length > 0 && (
        <Fragment key="__today">
          <div className="text-11 font-mono px-2 py-4 flex items-start gap-4 border-b border-brand/25">
            <span className="text-brand">☀</span>
            <span className="text-primary font-semibold">{t('Today')}</span>
            <span className="text-tertiary">{todayTasks.length}</span>
          </div>
          {columns.map((col) => {
            const items = byLaneCol.todayCols.get(col.key) ?? EMPTY_ROWS
            return (
              <KanbanColumnDropZone
                key={col.key}
                onDropTask={(id) => handleDropToday(id, col.key)}
                className="rounded-input flex flex-col gap-2 p-3 min-h-[52px] border-b border-brand/25"
                style={{ backgroundColor: 'color-mix(in srgb, var(--brand) 5%, transparent)' }}
              >
                {copyMode && items.length > 0 && (
                  <BatchTools items={items} label={`today · ${col.label}`} dragPayload={bulkPayload(col.key, undefined, true)} />
                )}
                {items.map((task) => (
                  <TodayCard key={task.id} task={task} grid={props} />
                ))}
              </KanbanColumnDropZone>
            )
          })}
          {showArchiveCol && <div className="border-b border-brand/25" aria-hidden />}
        </Fragment>
      )}
      {lanes.map((row, index) => {
        const { key } = row
        const lane = row.name || t('No lane')
        const collapsed = collapsedLanes.has(key)
        return (
        <Fragment key={key}>
          {row.agent && !lanes[index - 1]?.agent && (
            <AgentLanesRow {...{ agentsOpen, toggleAgents }} count={agentLanes.length} />
          )}
          <LaneLabel
            name={lane}
            rowKey={key}
            empty={!row.name}
            project={multi ? row.project : undefined}
            count={byLaneCol.laneN.get(key) ?? 0}
            collapsed={collapsed}
            onToggle={() => toggleLane(key)}
            onRename={(next) => renameLane(row, next)}
            onDelete={() => { void deleteLane(row) }}
            onDropLane={(dragged) => moveLaneBefore(dragged, key)}
            onPromote={row.agent ? () => { void promoteLane(row) } : undefined}
          />
          {columns.map((col) => {
            const items = byLaneCol.cells.get(`${key}\n${col.key}`) ?? EMPTY_ROWS
            if (col.strip) {
              return (
                <FoldCell
                  key={col.key}
                  open={!!openStrips[col.key]}
                  items={items}
                  onDropTask={(id) => handleDrop(id, col.key, row)}
                  render={(task) => (
                    <TaskDropSlot key={task.id} onDropTask={(id) => handleDrop(id, col.key, row, task.id)}>
                      <TaskCard task={task} {...linkProps(task)} compact showDesc={showDesc} copyMode={copyMode} showProject={multi} axes={axes} today={isToday(task, today)} onToggleToday={onCardToday} selectedIndex={selection.indexOf(task.id) + 1 || null} onSelect={toggleSelect} onEdit={onCardEdit} onRelease={onCardRelease} />
                    </TaskDropSlot>
                  )}
                />
              )
            }
            if (collapsed) {
              // One line: the count, the batch handle in copy mode, still
              // a drop target — tasks can land here without unfolding.
              return (
                <KanbanColumnDropZone
                  key={col.key}
                  onDropTask={(id) => handleDrop(id, col.key, row)}
                  className={`group/cell bg-elevated rounded-input px-6 h-24 flex items-center gap-6 ${col.className === 'state-doing' ? 'bg-brand/6' : ''}`}
                >
                  <span className={`text-11 font-mono tabular ${items.length ? 'text-secondary' : 'text-tertiary opacity-60'}`}>
                    {items.length}
                  </span>
                  {copyMode && items.length > 0 && (
                    <BatchTools
                      items={items}
                      label={`${col.label} · ${lane}`}
                      dragPayload={bulkPayload(col.key, row)}
                    />
                  )}
                  <button
                    type="button"
                    onClick={() => { setAddingLaneTarget(row); setAddingStatus(col.key) }}
                    className="ml-auto text-11 text-brand hover:text-brand-hover font-mono opacity-0 group-hover/cell:opacity-100 focus:opacity-100"
                    aria-label={t("Add task to {column} in lane {lane}", { column: col.label, lane })}
                  >
                    +
                  </button>
                </KanbanColumnDropZone>
              )
            }
            return (
              <KanbanColumnDropZone
                key={col.key}
                onDropTask={(id) => handleDrop(id, col.key, row)}
                className={`group/cell bg-elevated rounded-input p-4 flex flex-col gap-2 min-h-[60px] ${col.className === 'state-doing' ? 'bg-brand/6' : ''}`}
              >
                <div className="flex items-center justify-end gap-4 -mb-1 min-h-[16px]">
                  {copyMode && items.length > 0 && (
                    <BatchTools
                      items={items}
                      label={`${col.label} · ${lane}`}
                      dragPayload={bulkPayload(col.key, row)}
                    />
                  )}
                  <button
                    type="button"
                    onClick={() => { setAddingLaneTarget(row); setAddingStatus(col.key) }}
                    className="text-11 leading-none text-brand hover:text-brand-hover font-mono opacity-0 group-hover/cell:opacity-100 focus:opacity-100 transition-opacity"
                    aria-label={t("Add task to {column} in lane {lane}", { column: col.label, lane })}
                    title={t('Add task · {column} · {lane}', { column: col.label, lane })}
                  >
                    +
                  </button>
                </div>
                {foldStacks(items, tasks).map((item) => (
                  <TaskDropSlot
                    key={item.task.id}
                    onDropTask={(id) => handleDrop(id, col.key, row, item.task.id)}
                  >
                    <StackCard item={item} grid={props} compact />
                  </TaskDropSlot>
                ))}
              </KanbanColumnDropZone>
            )
          })}
          {showArchiveCol && (
          <FoldCell
            open={showArchived}
            items={archivedTasks.filter((t) => taskLaneKey(t) === key)}
            onDropTask={(id) => handleDrop(id, ARCHIVE, row)}
            render={(task) => (
              <TaskDropSlot key={task.id} onDropTask={(id) => handleDrop(id, ARCHIVE, row)}>
                <TaskCard task={task} {...linkProps(task)} compact showDesc={showDesc} copyMode={copyMode} showProject={multi} axes={axes} today={isToday(task, today)} onToggleToday={onCardToday} selectedIndex={selection.indexOf(task.id) + 1 || null} onSelect={toggleSelect} onEdit={onCardEdit} onRelease={onCardRelease} />
              </TaskDropSlot>
            )}
          />
          )}
        </Fragment>
        )
      })}
      {!agentsOpen && agentLanes.length > 0 && (
        <AgentLanesRow {...{ agentsOpen, toggleAgents }} count={agentLanes.length} />
      )}
      {/* Add-lane control (inline form, no prompt dialogs) */}
      <div className="col-span-full pt-6">
        {addingLane ? (
          <form
            onSubmit={(e) => { e.preventDefault(); void commitAddLane() }}
            className="flex items-center gap-6 px-4"
          >
            <input
              autoFocus
              value={laneDraft}
              maxLength={80}
              onChange={(e) => setLaneDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') { setAddingLane(false); setLaneDraft('') }
              }}
              placeholder={t('New lane name, such as an assignee')}
              className="bg-elevated text-primary border border-brand rounded-input px-8 py-2 text-11 font-mono w-[240px]"
              aria-label={t('New lane name')}
            />
            <button
              type="submit"
              className="text-11 font-mono text-brand hover:text-brand-hover"
            >
              {t('add')}
            </button>
            <Button variant="text" size="bare" onClick={() => { setAddingLane(false); setLaneDraft('') }}>
              {t('cancel')}
            </Button>
          </form>
        ) : (
          <button
            type="button"
            onClick={() => setAddingLane(true)}
            className="text-11 font-mono text-brand hover:text-brand-hover px-4"
          >
            {t('+ add lane')}
          </button>
        )}
      </div>
      {linksLayer}
    </div>
  )
}
