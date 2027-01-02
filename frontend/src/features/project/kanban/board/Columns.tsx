/**
 * The column board (My board & Agent board): macro columns and their
 * on-demand fractal subcolumns, with Today band, Done & looping Review
 * height limits, From agents attention split, strips and archive.
 */

import { Fragment } from 'react'
import { STRIP_HINTS, STRIP_TONES, bulkPayload, effectiveAttentionOf, foldStacks, isToday, partitionCollapsedReview, sortKeyForColumn } from '../model'
import { TaskCard, StackCard, TodayCard } from './Card'
import { BatchTools } from './controls'
import { KanbanColumnDropZone, TaskDropSlot } from './drag'
import { FoldColumn } from './folds'
import { ARCHIVE, EMPTY_ROWS } from './model'
import {
  AttentionDivider,
  CollapsedReviewFooter,
  FractalColumnHeader,
  FromAgentsGroups,
  columnBorderClass,
} from './Subcolumns'
import type { ColumnsGridProps } from './types'
import { t } from '../../../../i18n/scope/project'

export function ColumnsGrid(props: ColumnsGridProps) {
  const {
    gridRef, layer, columns, toggleExpandCol, todoAxis, setTodoAxis,
    openStrips, showArchiveCol, showArchived, tasksByStatus, toggleStrip,
    handleDrop, copyMode, sorts, setSort, setAddingStatus, archivedN, toggleArchived, todayTasks,
    byLaneCol, handleDropToday, linkProps, multi, axes, onCardToday, onCardEdit,
    onCardRelease, showDesc, today, selection, toggleSelect, tasks,
    mentions, noteCounts, evidenceCounts, archivedTasks, linksLayer, doneLimit,
    doneExpanded, setDoneExpanded, reviewLimit, reviewExpanded, setReviewExpanded,
  } = props

  const renderStripCard = (colKey: string) => (task: (typeof tasks)[number]) => (
    <TaskDropSlot key={task.id} onDropTask={(id) => handleDrop(id, colKey, undefined, task.id)}>
      <TaskCard
        task={task}
        layer={layer}
        {...linkProps(task)}
        showDesc={showDesc}
        copyMode={copyMode}
        showProject={multi}
        axes={axes}
        notesN={noteCounts[task.id]}
        evidenceN={evidenceCounts[task.id]}
        mention={mentions[task.id]}
        today={isToday(task, today)}
        onToggleToday={onCardToday}
        selectedIndex={selection.indexOf(task.id) + 1 || null}
        onSelect={toggleSelect}
        onEdit={onCardEdit}
        onRelease={onCardRelease}
      />
    </TaskDropSlot>
  )

  return (
    <div ref={gridRef}
      className="relative grid gap-6"
      style={{
        gridTemplateColumns: `${columns.map((c) => (c.strip && !openStrips[c.key] ? '28px' : 'minmax(200px, 1fr)')).join(' ')}${showArchiveCol ? (showArchived ? ' minmax(200px, 1fr)' : ' 28px') : ''}`,
        minWidth: `${columns.reduce((w, c) => w + (c.strip && !openStrips[c.key] ? 32 : 210), 0) + (showArchiveCol ? (showArchived ? 210 : 32) : 0)}px`,
      }}
    >
      {columns.map((col) => {
        const items = tasksByStatus[col.key] || []
        if (col.strip) {
          const renderCard = renderStripCard(col.key)
          return (
            <FoldColumn
              key={col.key}
              label={col.label}
              n={items.length}
              open={!!openStrips[col.key]}
              onToggle={() => toggleStrip(col.key)}
              onDropTask={(id) => handleDrop(id, col.key)}
              hint={STRIP_HINTS[col.key] ?? t('Drop a card here')}
              tone={STRIP_TONES[col.key]}
            >
              {col.key === 'agent'
                ? <FromAgentsGroups items={items} renderCard={renderCard} />
                : items.map(renderCard)}
            </FoldColumn>
          )
        }

        // Finished deliveries pile up: the whole Review column, or its To accept
        // subcolumn once expanded, shows what needs a decision and caps the rest.
        const agentReview = layer === 'agent' && col.macroKey === 'review'
        const cappedReview = agentReview && (!col.expanded || col.key === 'review:sub:to_accept')
        const reviewPart = cappedReview ? partitionCollapsedReview(items, reviewLimit) : null
        // In the hand-made order Review reads Critical, May need attention,
        // Internal; the levels are named in an expanded subcolumn.
        const attentionOrder = agentReview && (sorts[sortKeyForColumn(col.key)] ?? 'manual') === 'manual'
        const attentionRuns = attentionOrder && !!col.expanded
        const limitedDone = col.key === 'done' && items.length > doneLimit
        // The cap only leaves cards out: what stays keeps the column's order.
        // A stack is kept whole when any of its steps is, so its head stays its head.
        const keptRows = reviewPart ? [...reviewPart.attention, ...reviewPart.shownReady] : null
        const kept = keptRows ? new Set(keptRows.map((task) => task.id)) : null
        const keptStacks = new Set((keptRows ?? []).map((task) => task.stack_id || '').filter(Boolean))
        const shownRaw = kept
          ? items.filter((task) => kept.has(task.id) || keptStacks.has(task.stack_id || ''))
          : limitedDone
            ? items.slice(0, doneLimit)
            : items
        // A stack stands where its head's level is, whatever its tail's level:
        // each level is one run, and its count is the cards shown under it.
        const folded = foldStacks(shownRaw, tasks)
        // (`shownRaw` is already in that order, so a head's place in it is its place in its level.)
        const headOrder = new Map(shownRaw.map((task, i) => [task.id, i]))
        const shown = attentionOrder
          ? [...folded].sort((x, y) => (headOrder.get(x.task.id) ?? 0) - (headOrder.get(y.task.id) ?? 0))
          : folded
        const attentionN = { critical: 0, may_need: 0, internal: 0 }
        if (attentionRuns) for (const item of shown) attentionN[effectiveAttentionOf(item.task)] += 1

        return (
          <KanbanColumnDropZone
            key={col.key}
            onDropTask={(id) => handleDrop(id, col.key)}
            label={`${col.label} column`}
            className={`dash-column bg-elevated rounded-input p-6 flex flex-col gap-3 min-h-[180px] ${
              col.expanded && !col.groupStart ? 'border-l border-dashed border-border-default' : ''
            }`}
          >
            <div className={`pb-3 border-b-2 ${columnBorderClass(col.className)}`}>
              <FractalColumnHeader
                col={col}
                items={items}
                copyMode={copyMode}
                sorts={sorts}
                setSort={setSort}
                onAdd={() => setAddingStatus(col.key)}
                onToggleSubcolumns={toggleExpandCol}
                todoAxis={todoAxis}
                onTodoAxis={setTodoAxis}
              />
            </div>
            {todayTasks.length > 0 && (() => {
              const mine = byLaneCol.todayCols.get(col.key) ?? EMPTY_ROWS
              return (
                <KanbanColumnDropZone
                  onDropTask={(id) => handleDropToday(id, col.key)}
                  className="rounded-input flex flex-col gap-2 p-3 min-h-[44px] border-b border-brand/25 mb-1"
                  style={{ backgroundColor: 'color-mix(in srgb, var(--brand) 5%, transparent)' }}
                >
                  {mine.length > 0 && (
                    <span className="flex items-center gap-6">
                      <span className="text-10 font-mono text-brand/80">{t('☀ today ·')} {mine.length}</span>
                      {copyMode && (
                        <BatchTools items={mine} label={`today · ${col.label}`} dragPayload={bulkPayload(col.key, undefined, true)} />
                      )}
                    </span>
                  )}
                  {mine.map((task) => (
                    <TodayCard key={task.id} task={task} grid={props} />
                  ))}
                </KanbanColumnDropZone>
              )
            })()}
            {items.length === 0 && (
              <div className="text-11 text-tertiary italic py-2">{t('Empty')}</div>
            )}
            {shown.map((item, idx) => {
              const level = effectiveAttentionOf(item.task)
              const startsRun = attentionRuns && (idx === 0 || effectiveAttentionOf(shown[idx - 1]!.task) !== level)
              return (
                <Fragment key={item.task.id}>
                  {startsRun && <AttentionDivider level={level} n={attentionN[level]} />}
                  <TaskDropSlot onDropTask={(id) => handleDrop(id, col.key, undefined, item.task.id)}>
                    <StackCard item={item} grid={props} />
                  </TaskDropSlot>
                </Fragment>
              )
            })}
            {reviewPart && (
              <CollapsedReviewFooter
                totalItemsCount={items.length}
                hiddenReadyCount={items.length - shownRaw.length}
                totalReadyCount={reviewPart.totalReadyCount}
                reviewExpanded={reviewExpanded}
                onToggleReviewExpanded={() => setReviewExpanded(!reviewExpanded)}
                handoverTo={props.handoverTo}
              />
            )}
            {col.key === 'done' && (limitedDone || doneExpanded) && (
              <button
                type="button"
                onClick={() => setDoneExpanded(!doneExpanded)}
                className="text-11 font-mono text-tertiary hover:text-brand text-left py-2"
              >
                {limitedDone
                  ? t('+ {n} older · show all', { n: items.length - shownRaw.length })
                  : t('− hide older')}
              </button>
            )}
          </KanbanColumnDropZone>
        )
      })}
      {showArchiveCol && (
      <FoldColumn
        label={t('Archived')}
        n={archivedN}
        open={showArchived}
        onToggle={toggleArchived}
        onDropTask={(id) => handleDrop(id, ARCHIVE)}
        hint={t('Drop a card or a batch handle here to archive it')}
        footer={t('Drag a card to the board to restore it')}
      >
        {archivedTasks.map((task) => (
          <TaskDropSlot key={task.id} onDropTask={(id) => handleDrop(id, ARCHIVE)}>
            <TaskCard task={task} layer={layer} {...linkProps(task)} showDesc={showDesc} copyMode={copyMode} showProject={multi} axes={axes} today={isToday(task, today)} onToggleToday={onCardToday} selectedIndex={selection.indexOf(task.id) + 1 || null} onSelect={toggleSelect} onEdit={onCardEdit} onRelease={onCardRelease} />
          </TaskDropSlot>
        ))}
      </FoldColumn>
      )}
      {linksLayer}
    </div>
  )
}
