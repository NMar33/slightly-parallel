/**
 * The month's own parts: the grid of days and the panel of the picked day.
 * They hold no state of their own — the picked day, the day a drag is over
 * and every action come in as props — so the Calendar page drives them from
 * its URL hash and another host can drive them from its own state.
 */
import { useEffect, useState, type DragEvent, type KeyboardEvent } from 'react'
import { ChevronLeft, ChevronRight, Flag, Plus } from 'lucide-react'

import { LABEL } from '../../../components/ui'
import { WEEKDAYS, addDays, monthLabel, monthOf, type CalEntry, type CalSession, type CalSprint, type CalTask, type DayFacts, type DayItem, type Milestone, type Quick } from '../model'
import { MonthPicker } from '../MonthPicker'
import { DayHeading, FactsLine, HoursByProject, QuickAdd, SessionsOfDay } from '../parts'
import { DensityBar, ItemPill } from '../pills'

import { t, tn } from '../../../i18n/scope/pages'

const MAX_PILLS = 4

/** What a click on a pill does; a kind left out is drawn as text (a read-only host). */
export type PillHandlers = {
  showProject?: boolean
  onTask?: (t: CalTask) => void
  onEntry?: (e: CalEntry) => void
  onMilestone?: (m: Milestone) => void
}

/** A sprint's run through the shown range, in the colour it is drawn in. */
export type SprintBand = { sprint: CalSprint; from: string; to: string; open: boolean; color: string }

type DensityMax = { sessions: number; commits: number; lines: number; hours: number }

// ---------------------------------------------------------------------------
// The month's name and its steps
// ---------------------------------------------------------------------------

/**
 * The month's name, a button that opens a picker of months and years, and
 * the steps beside it: the previous month, this month with today picked,
 * the next. `hints` names the host's keys in the titles (the Calendar
 * page's ← → t); a host without them leaves it out.
 */
export function MonthNav({ month, today, onPick, onStep, onToday, hints = false }: {
  /** The shown month, `YYYY-MM`. */
  month: string
  /** Today, an ISO day. */
  today: string
  onPick: (month: string) => void
  onStep: (months: number) => void
  onToday: () => void
  hints?: boolean
}) {
  return (
    <div className="flex items-center gap-8">
      <MonthPicker month={month} label={monthLabel(month)} today={monthOf(today)} onPick={onPick} className="text-16 font-semibold text-primary tabular whitespace-nowrap min-w-[150px]" />
      <div className="inline-flex items-center rounded-input border border-border-default overflow-hidden">
        <button type="button" onClick={() => onStep(-1)} aria-label={t('Previous month')} title={hints ? t('Previous month (←)') : t('Previous month')} className="h-24 w-24 inline-flex items-center justify-center text-tertiary hover:text-primary hover:bg-hover"><ChevronLeft size={14} aria-hidden /></button>
        <button type="button" onClick={onToday} title={hints ? t('This month, today picked (t)') : t('This month, today picked')} className="h-24 px-8 text-11 font-mono text-tertiary hover:text-primary hover:bg-hover border-x border-border-default">{t('today')}</button>
        <button type="button" onClick={() => onStep(1)} aria-label={t('Next month')} title={hints ? t('Next month (→)') : t('Next month')} className="h-24 w-24 inline-flex items-center justify-center text-tertiary hover:text-primary hover:bg-hover"><ChevronRight size={14} aria-hidden /></button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// The month — weekday heads and the weeks of days
// ---------------------------------------------------------------------------

export function MonthGrid({
  weeks, month, today, sel, byDay, days, max, showFacts, sprints, onPick, compact = false,
  over = null, onDragOver, onDragLeave, onDrop, onTask, onEntry, onMilestone, showProject,
}: {
  /** Monday-first weeks of ISO days (`monthGrid`). */
  weeks: string[][]
  /** The shown month, `YYYY-MM`; days outside it are dimmed. */
  month: string
  today: string
  /** The picked day, '' for none. */
  sel: string
  byDay: Map<string, DayItem[]>
  days: Record<string, DayFacts>
  max: DensityMax
  showFacts: boolean
  sprints: SprintBand[]
  onPick: (day: string) => void
  /** A narrow host: each day its number and its work's density only, no item lines (they would be cut to a few letters). */
  compact?: boolean
  /** The day a drag is over, null for none; the drag props are left out where nothing can be dropped. */
  over?: string | null
  onDragOver?: (e: DragEvent, day: string) => void
  onDragLeave?: (day: string) => void
  onDrop?: (e: DragEvent, day: string) => void
} & PillHandlers) {
  // One day takes Tab (the picked one, else today, else the month's first); the arrows walk the days from it.
  const shown = weeks.flat()
  const first = shown.find((d) => monthOf(d) === month) ?? shown[0]
  // The day the keyboard was last on keeps the Tab stop, so Shift+Tab back lands where it left.
  const [visited, setVisited] = useState('')
  // A day picked or a month shown from outside the grid («today», the month's steps) takes the Tab stop back.
  useEffect(() => { setVisited('') }, [sel, month])
  const tabStop = [visited, sel, today].find((d) => d && shown.includes(d)) ?? first
  const walk = (e: KeyboardEvent<HTMLElement>, day: string) => {
    const step = ({ ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 } as Record<string, number>)[e.key]
    if (!step) return
    const next = e.currentTarget.parentElement?.parentElement?.querySelector<HTMLElement>(`[data-day="${addDays(day, step)}"]`)
    // The page's own arrows (a month back or on) wait while a day has the focus.
    e.preventDefault()
    e.stopPropagation()
    next?.focus()
  }
  return (
    <>
      <div className="grid" style={{ gridTemplateColumns: 'repeat(7, minmax(0, 1fr))' }}>
        {WEEKDAYS.map((w, i) => (
          <div key={w} className={`px-6 pb-4 text-10 uppercase tracking-wider font-mono ${i >= 5 ? 'text-tertiary/70' : 'text-tertiary'}`}>{w}</div>
        ))}
      </div>
      <div className="rounded-card border border-border-subtle overflow-hidden bg-surface">
        {weeks.map((week, wi) => (
          <div key={week[0]} className={`grid ${wi > 0 ? 'border-t border-border-subtle' : ''}`} style={{ gridTemplateColumns: 'repeat(7, minmax(0, 1fr))' }}>
            {week.map((day, di) => (
              <DayCell
                key={day}
                day={day}
                today={today}
                inMonth={monthOf(day) === month}
                weekend={di >= 5}
                first={di === 0}
                picked={sel === day}
                tabStop={tabStop === day}
                onWalk={(e) => walk(e, day)}
                onVisit={() => setVisited(day)}
                compact={compact}
                over={over === day}
                items={byDay.get(day) ?? []}
                facts={days[day]}
                max={max}
                showFacts={showFacts}
                sprints={sprints.filter((s) => s.from <= day && day <= s.to)}
                onPick={() => onPick(day)}
                onDragOver={onDragOver && ((e) => onDragOver(e, day))}
                onDragLeave={onDragLeave && (() => onDragLeave(day))}
                onDrop={onDrop && ((e) => onDrop(e, day))}
                onTask={onTask}
                onEntry={onEntry}
                onMilestone={onMilestone}
                showProject={showProject}
              />
            ))}
          </div>
        ))}
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// One day of the grid
// ---------------------------------------------------------------------------

function DayCell({
  day, today, inMonth, weekend, first, picked, tabStop, onWalk, onVisit, compact, over, items, facts, max, showFacts, sprints,
  onPick, onDragOver, onDragLeave, onDrop, onTask, onEntry, onMilestone, showProject,
}: {
  day: string
  today: string
  inMonth: boolean
  weekend: boolean
  first: boolean
  picked: boolean
  /** The day Tab reaches in the grid; the others by the arrows. */
  tabStop: boolean
  onWalk: (e: KeyboardEvent<HTMLElement>) => void
  /** The day got the focus: it keeps the grid's Tab stop. */
  onVisit: () => void
  compact: boolean
  over: boolean
  items: DayItem[]
  facts: DayFacts | undefined
  max: DensityMax
  showFacts: boolean
  sprints: SprintBand[]
  onPick: () => void
  onDragOver?: (e: DragEvent) => void
  onDragLeave?: () => void
  onDrop?: (e: DragEvent) => void
} & PillHandlers) {
  const isToday = day === today
  const past = day < today
  const shown = items.slice(0, MAX_PILLS)
  const more = items.length - shown.length
  const num = Number(day.slice(8))
  return (
    <div
      role="button"
      tabIndex={tabStop ? 0 : -1}
      onFocus={(e) => { if (e.target === e.currentTarget) onVisit() }}
      data-day={day}
      aria-label={`${day}${items.length ? `, ${tn(items.length, '{n} item', '{n} items')}` : ''}`}
      aria-pressed={picked}
      onClick={onPick}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onPick() } else onWalk(e)
      }}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
      className={`relative min-w-0 ${compact ? 'min-h-[48px]' : 'min-h-[104px]'} flex flex-col gap-2 p-4 pt-6 cursor-pointer transition-colors ${first ? '' : 'border-l border-border-subtle'} ${
        over ? 'bg-brand-glow' : picked ? 'bg-hover' : weekend ? 'bg-elevated/40 hover:bg-hover' : 'hover:bg-hover'
      } ${inMonth ? '' : 'opacity-50'}`}
    >
      {/* Sprint strips: thin, at the very top, one per sprint that runs through the day. */}
      {sprints.length > 0 && (
        <div className="absolute left-0 right-0 top-0 flex flex-col gap-1" aria-hidden>
          {sprints.map((s) => (
            <span
              key={s.sprint.id}
              title={t('{name} · sprint', { name: s.sprint.name })}
              className="block h-2"
              style={{
                backgroundColor: s.color,
                opacity: 0.7,
                marginLeft: s.sprint.started === day ? 4 : 0,
                marginRight: s.to === day && !s.open ? 4 : 0,
                borderRadius: `${s.sprint.started === day ? 2 : 0}px ${s.to === day && !s.open ? 2 : 0}px ${s.to === day && !s.open ? 2 : 0}px ${s.sprint.started === day ? 2 : 0}px`,
              }}
            />
          ))}
        </div>
      )}
      <div className="flex items-start justify-between gap-4 min-w-0">
        <span
          className={`inline-flex items-center justify-center min-w-[20px] h-20 px-4 rounded-pill text-11 tabular font-mono ${
            isToday ? 'bg-brand text-on-brand font-semibold' : past ? 'text-tertiary' : 'text-secondary'
          }`}
          title={isToday ? t('today') : day}
        >
          {num}
        </span>
        {showFacts && facts && facts.sessions + facts.commits + facts.add + facts.del + facts.hours_min > 0 && <DensityBar facts={facts} max={max} height={14} className="shrink-0 pr-2" />}
      </div>
      {/* Compact: no item lines, so the count says a day has something on it (the bars show past work only). */}
      {compact && items.length > 0 && <span aria-hidden data-day-count className="px-4 text-10 font-mono text-tertiary truncate">{tn(items.length, '{n} item', '{n} items')}</span>}
      {/* A click on a pill that opens its item is the item's; on a pill drawn as text, the day's. */}
      {!compact && <div className="flex flex-col gap-1 min-w-0" onClick={(e) => { if ((e.target as Element).closest('button')) e.stopPropagation() }}>
        {shown.map((it) => (
          <ItemPill key={`${it.kind}:${it.id}`} item={it} dense showProject={showProject} onTask={onTask} onEntry={onEntry} onMilestone={onMilestone} />
        ))}
        {more > 0 && (
          <button type="button" onClick={onPick} className="text-left text-10 font-mono text-tertiary hover:text-primary px-4 h-16" title={t('Open the day')}>
            {t('+{n} more', { n: more })}
          </button>
        )}
      </div>}
    </div>
  )
}

// ---------------------------------------------------------------------------
// The picked day
// ---------------------------------------------------------------------------

export function DayPanel({
  day, today, project, projects, items, facts, sessions, onClose, onNewTask, onNewEntry, onNewMilestone, onSession, opens,
  byProject = false, escCloses = true, wide = false, onTask, onEntry, onMilestone, showProject,
}: {
  day: string
  today: string
  /** The project a new line is written under, and the ones it can pick: with the write actions only. */
  project?: string
  projects?: string[]
  items: DayItem[]
  facts: DayFacts | undefined
  sessions: CalSession[]
  onClose: () => void
  /** The write actions: the quick-add line and the new task, entry and milestone buttons. Left out, the day is read only. */
  onNewTask?: (date: string, title?: string, project?: string) => void
  onNewEntry?: (date: string, seed?: Quick | null) => void
  onNewMilestone?: (date: string) => void
  /** A chat of the day picked; left out, each chat is a link to its page. */
  onSession?: (s: CalSession) => void
  /** With `onSession`: which chats it can open; the others are plain rows. */
  opens?: (s: CalSession) => boolean
  /** The day's logged time split by project, under its work line. */
  byProject?: boolean
  /** Escape closes the day (the Calendar page's key); the close button says so. */
  escCloses?: boolean
  /** Under the month rather than beside it: the host's full width. */
  wide?: boolean
} & PillHandlers) {
  return (
    <aside className={`${wide ? 'w-full' : 'w-[320px]'} shrink-0 flex flex-col gap-10 rounded-card border border-brand/40 bg-surface p-12 max-h-[calc(100vh-220px)] overflow-y-auto`} aria-label={t('Day {date}', { date: day })}>
      <div className="flex items-start gap-8">
        <DayHeading date={day} today={today} />
        <button type="button" onClick={onClose} aria-label={t('Close the day')} title={escCloses ? t('Close (Esc)') : undefined} className="ml-auto text-10 font-mono text-tertiary hover:text-primary">× {t('close')}</button>
      </div>
      {project !== undefined && onNewTask && onNewEntry && onNewMilestone && <>
      {/* Keyed by the scope: a new board means a new default project for the line. */}
      <QuickAdd key={project} project={project} projects={projects} date={day} onTask={(title, date, proj) => onNewTask(date, title, proj)} onOpen={(qk) => onNewEntry(day, qk)} autoFocus />
      <div className="flex items-center gap-6 flex-wrap text-11 font-mono">
        <button type="button" disabled={projects?.length === 0} onClick={() => onNewTask(day)} className="h-20 px-8 rounded-pill border border-border-default text-tertiary hover:text-primary hover:border-border-strong inline-flex items-center gap-4" title={t('A task due this day')}><Plus size={11} aria-hidden /> {t('task')}</button>
        <button type="button" disabled={projects?.length === 0} onClick={() => onNewEntry(day)} className="h-20 px-8 rounded-pill border border-border-default text-tertiary hover:text-primary hover:border-border-strong inline-flex items-center gap-4" title={t('A meeting, deadline, reminder or note on this day')}><Plus size={11} aria-hidden /> {t('entry')}</button>
        <button type="button" disabled={projects?.length === 0} onClick={() => onNewMilestone(day)} className="h-20 px-8 rounded-pill border border-border-default text-tertiary hover:text-primary hover:border-border-strong inline-flex items-center gap-4" title={t('A milestone with this target day')}><Flag size={11} aria-hidden /> {t('milestone')}</button>
      </div>
      </>}
      <div className="flex flex-col gap-2">
        <span className={LABEL}>{t('on this day')} <span className="normal-case tracking-normal tabular">{items.length}</span></span>
        {items.length === 0 && <p className="text-11 text-tertiary">{t('Nothing planned.')}</p>}
        {items.map((it) => (
          <ItemPill key={`${it.kind}:${it.id}`} item={it} showWhy showProject={showProject} onTask={onTask} onEntry={onEntry} onMilestone={onMilestone} />
        ))}
      </div>
      <div className="flex flex-col gap-4 border-t border-border-subtle pt-8">
        <span className={LABEL}>{t('the work')}</span>
        {facts ? <FactsLine facts={facts} /> : <p className="text-10 font-mono text-tertiary">{t('quiet')}</p>}
        {byProject && facts?.hours_by_project && <HoursByProject minutes={facts.hours_by_project} />}
        <SessionsOfDay sessions={sessions} date={day} onSession={onSession} opens={opens} />
      </div>
    </aside>
  )
}
