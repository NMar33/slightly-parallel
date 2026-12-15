/*
 * The task window's milestone field. A few short milestones are a row of
 * buttons, one click each. Past that the field shows the one milestone
 * picked and takes one row, however many the project has: a click opens the
 * list with a search box; milestones already reached are folded under their
 * own line.
 */

import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Check, ChevronDown } from 'lucide-react'

import { Segmented } from '../../../../components/Segmented'
import { FIELD, LABEL } from '../../../../components/ui'
import { t } from '../../../../i18n/scope/project'
import type { MilestoneOption } from './types'

const reached = (m: MilestoneOption) => m.status === 'reached'
const LIST_WIDTH = 320

/** The word on a milestone's button. */
const word = (m: MilestoneOption) => `${m.title}${reached(m) ? t(' · reached') : ''}`

/** A row of buttons holds this many milestones at most… */
export const ROW_MILESTONES = 3
/**
 * …and this many characters over all their names: in a 1000 px window the
 * row is about 320 px wide, a button about 7 px a character and its padding.
 * More than that would scroll sideways.
 */
export const ROW_CHARS = 40

/** Whether the milestones fit a row of buttons; otherwise they go behind the field's list. */
export function asRow(milestones: MilestoneOption[]): boolean {
  return milestones.length <= ROW_MILESTONES && milestones.reduce((n, m) => n + word(m).length, 0) <= ROW_CHARS
}

/**
 * The milestone of the task: a row of buttons while they are few and short
 * and the row fits its place, the field with its list otherwise. The count
 * and the characters are the rule in a wide window; in a narrow one the row
 * is measured, and one that would scroll sideways gives way to the field.
 */
export function MilestoneField(props: { milestones: MilestoneOption[]; value: string; onChange: (id: string) => void }) {
  const few = asRow(props.milestones)
  const place = useRef<HTMLDivElement>(null)
  const row = useRef<HTMLDivElement>(null)
  const [tight, setTight] = useState(false)
  useLayoutEffect(() => {
    if (!few) return
    const measure = () => { if (place.current && row.current) setTight(row.current.scrollWidth > place.current.clientWidth + 1) }
    measure()
    const watch = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    if (place.current) watch?.observe(place.current)
    return () => watch?.disconnect()
  }, [few, props.milestones])
  if (!few) return <MilestoneList {...props} />
  return (
    // A row of its own: a milestone's name is a sentence, not a word.
    <div ref={place} className="col-span-full flex flex-col gap-3 min-w-0" data-milestone-row={tight ? undefined : true}>
      {tight
        ? <MilestoneList {...props} />
        : <span className={LABEL} title={t('The milestone this task is for')}>{t('Milestone')}</span>}
      {/* When the row does not fit it stays as the measure only: not seen, not reached, not read. */}
      <div ref={row} className={tight ? 'h-0 overflow-hidden invisible' : 'overflow-hidden'} aria-hidden={tight || undefined}>
        <Segmented label={t('Milestone')} value={props.value} onChange={props.onChange} clearable
          options={props.milestones.map((m) => [m.id, word(m)] as const)} />
      </div>
    </div>
  )
}

function MilestoneList({ milestones, value, onChange }: {
  milestones: MilestoneOption[]
  value: string
  onChange: (id: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const picked = milestones.find((m) => m.id === value)
  // The reached ones start folded, unless the pick is one of them or a search looks through them;
  // a click on their line then says otherwise, until the search changes.
  const [fold, setFold] = useState<boolean | null>(null)
  const box = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const search = useRef<HTMLInputElement>(null)
  const listId = useId()
  const several = useMemo(() => new Set(milestones.map((m) => m.project)).size > 1, [milestones])

  // The list hangs from the field's left edge, or from its right one when it would leave the window there.
  const [fromRight, setFromRight] = useState(false)
  useLayoutEffect(() => {
    if (!open || !box.current) return
    const field = box.current.getBoundingClientRect()
    const frame = box.current.closest<HTMLElement>('[role="dialog"]')?.getBoundingClientRect()
    setFromRight(field.left + LIST_WIDTH > (frame ? frame.right : window.innerWidth) - 8)
  }, [open])

  const close = (refocus = true) => { setOpen(false); setQuery(''); setFold(null); if (refocus) button.current?.focus() }
  useEffect(() => {
    if (!open) return
    search.current?.focus({ preventScroll: true })
    const away = (event: MouseEvent) => { if (!box.current?.contains(event.target as Node)) close(false) }
    document.addEventListener('mousedown', away)
    return () => document.removeEventListener('mousedown', away)
  }, [open])

  const q = query.trim().toLowerCase()
  const match = (m: MilestoneOption) => !q || m.title.toLowerCase().includes(q) || m.project.toLowerCase().includes(q)
  const ahead = milestones.filter((m) => !reached(m) && match(m))
  const done = milestones.filter((m) => reached(m) && match(m))
  const showDone = fold ?? (Boolean(q) || Boolean(picked && reached(picked)))
  const pick = (id: string) => { onChange(id); close() }

  const row = (m: MilestoneOption) => (
    <li key={m.id} role="option" aria-selected={m.id === value}>
      <button type="button" onClick={() => pick(m.id)} title={m.title}
        className={`w-full flex items-center gap-6 px-8 py-4 text-left text-12 hover:bg-hover ${m.id === value ? 'text-primary' : 'text-secondary'}`}>
        <span className="w-12 shrink-0 text-brand">{m.id === value && <Check size={12} />}</span>
        <span className="flex-1 min-w-0 truncate">{m.title}</span>
        {several && <span className="shrink-0 text-10 font-mono text-tertiary">{m.project}</span>}
      </button>
    </li>
  )

  return (
    <div ref={box} className="relative flex flex-col gap-3 min-w-0" data-milestone-field
      onKeyDown={(event) => { if (open && event.key === 'Escape') { event.stopPropagation(); close() } }}>
      <span className={LABEL} title={t('The milestone this task is for')}>{t('Milestone')}</span>
      <button ref={button} type="button" aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listId : undefined}
        aria-label={`${t('Milestone')}: ${picked ? picked.title : t('none')}`} title={picked?.title}
        onClick={() => (open ? close() : setOpen(true))}
        className={`${FIELD} flex items-center gap-6 text-left min-w-0`}>
        <span className={`flex-1 min-w-0 truncate ${picked ? '' : 'text-tertiary'}`}>
          {picked ? word(picked) : t('none')}
        </span>
        <ChevronDown size={12} className="shrink-0 text-tertiary" />
      </button>
      {open && (
        <div className={`absolute ${fromRight ? 'right-0' : 'left-0'} top-full z-10 mt-2 max-w-[80vw] rounded-input border border-border-strong bg-elevated shadow-lg flex flex-col`} style={{ width: LIST_WIDTH }}>
          <input ref={search} type="search" value={query} onChange={(event) => { setQuery(event.target.value); setFold(null) }} aria-label={t('Find a milestone')}
            placeholder={t('Find a milestone')} className="m-6 h-24 px-8 rounded-input border border-border-default bg-surface text-12 text-primary" />
          <ul id={listId} role="listbox" aria-label={t('Milestone')} className="m-0 p-0 pb-4 list-none max-h-[240px] overflow-y-auto">
            {!q && (
              <li role="option" aria-selected={value === ''}>
                <button type="button" onClick={() => pick('')} className="w-full flex items-center gap-6 px-8 py-4 text-left text-12 text-tertiary hover:bg-hover">
                  <span className="w-12 shrink-0 text-brand">{value === '' && <Check size={12} />}</span>{t('none')}
                </button>
              </li>
            )}
            {ahead.map(row)}
            {done.length > 0 && (
              <li role="presentation">
                <button type="button" aria-expanded={showDone} onClick={() => setFold(!showDone)}
                  className="w-full px-8 py-4 text-left text-10 font-mono uppercase tracking-wide text-tertiary hover:text-primary">
                  {showDone ? '▾' : '▸'} {t('Reached · {n}', { n: done.length })}
                </button>
              </li>
            )}
            {showDone && done.map(row)}
            {ahead.length + done.length === 0 && <li role="presentation" className="px-8 py-6 text-12 text-tertiary">{t('No milestone by that name')}</li>}
          </ul>
        </div>
      )}
    </div>
  )
}
