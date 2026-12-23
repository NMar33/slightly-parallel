import { RestoreActions, restoreCaption, restoreError } from '../../agentops/RestoreActions'
import { WorkspaceState } from '../../agentops/WorkspaceState'
import { PingMark, usePingDescription } from './PingMark'
/**
 * The small parts of SP Aqua's window: the state dot, a workspace swatch,
 * the snapshot tile, the menus (a tab's, a group's, "+"), and the restore
 * card. Drawn with the design round's classes (aqua.css, `.aq[data-v='j']`
 * maps them onto Slightly Parallel's own tokens).
 */

import { useCallback, useContext, useId, useLayoutEffect, useRef, useState, type FocusEvent, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react'
import { Check, ExternalLink, Moon, RotateCcw, Server, SquareTerminal, Sun, X } from 'lucide-react'

import { usePopover } from '../../../hooks/usePopover'
import { useSnapshot, type RestoreProgress, type RestoreResult, type RestoreRow, type ServiceStatus } from './api'
import { roleOf, shownOf, stateBucketOf, type AquaSession, type DotSession, type Group, type Shown, type Workspace } from './model'
import { STALL_WORD, waitsForYou } from '../../terminal/stall'
import { t, tn } from '../../../i18n/scope/aqua'
import { cardHeight, cardShift, TitleRowRefocus, useOneTitleCard } from './titleCard'
import { detailHoldsTitleRow } from './detail/detailStore'

export const lane = (n: number) => `var(--lane-${Math.min(8, Math.max(1, n || 1))})`

export const SHOWN_WORD: Record<Shown, string> = {
  working: t('working'), waiting: t('your turn'), asleep: t('asleep'), ended: t('ended'), idle: t('a prompt'), unknown: t('unknown'),
  starting: t('starting…'),
}

export function Dot({ s, size }: { s: DotSession; size?: number }) {
  const bucket = stateBucketOf(s)
  const cls = bucket === 'working' || bucket === 'waiting' || bucket === 'asleep' ? bucket : 'idle'
  const label = s.stall && !waitsForYou(s) ? STALL_WORD[s.stall.code] : SHOWN_WORD[shownOf(s)]
  return (
    <span role="img" className={`aq-dot ${cls}`} title={label} aria-label={label}
      style={{ ...(size ? { width: size, height: size } : {}), ...(bucket === 'ended' ? { opacity: 0.35 } : {}) }} />
  )
}

export function Swatch({ w, size = 8 }: { w: Pick<Workspace, 'color'>; size?: number }) {
  return <span aria-hidden className="inline-block shrink-0 rounded-[2px]" style={{ width: size, height: size, background: lane(w.color) }} />
}

export function RoleIcon({ s }: { s: AquaSession }) {
  const r = roleOf(s)
  if (r === 'server') return <Server size={11} className="aq-ink3 shrink-0" aria-label={t('server')} />
  if (r === 'shell') return <SquareTerminal size={11} className="aq-ink3 shrink-0" aria-label={t('shell')} />
  return null
}

type DataAttributes = { [key: `data-${string}`]: string | boolean | undefined }

/** One part of a StackBar: its share of the whole and its colour. */
export interface StackPart { key: string; value: number; color: string }

/**
 * A stacked bar: each part's width is its share of the sum, on the hover
 * ground. The size comes from `className`; parts of zero are left out.
 */
export function StackBar({ label, parts, className = '' }: { label: string; parts: readonly StackPart[]; className?: string }) {
  return (
    <span role="img" aria-label={label} className={`flex rounded-full overflow-hidden ${className}`} style={{ background: 'var(--aq-hover)' }}>
      {parts.map((p) => p.value > 0 && <span key={p.key} style={{ flex: p.value, background: p.color }} />)}
    </span>
  )
}

/** A title-row control drawn as a small square, as the resource meter's. */
export const TITLE_SQUARE = 'inline-flex h-[24px] items-center rounded-input border border-border-subtle px-3 hover:bg-hover'

/**
 * A title-row square's two lines (the clock, the time square): a value on
 * top, a small line under it. The small line goes first when room or the
 * row's height runs short (aqua.css, `data-square-small`).
 */
export function SquareLines({ top, small }: { top: ReactNode; small?: ReactNode }) {
  return <>
    <span data-square-top className="inline-flex items-center font-mono tabular-nums text-10 !leading-[1] whitespace-nowrap">{top}</span>
    {/* words in a truncating span, so a long line ends in «…» (a flex line itself cannot) */}
    {small !== undefined && <span data-square-small className="inline-flex items-center gap-2 text-[9px] leading-[10px] text-tertiary whitespace-nowrap">
      {typeof small === 'string' ? <span className="truncate min-w-0">{small}</span> : small}
    </span>}
  </>
}

/**
 * A title-row card's open state, on the app's popover (hooks/usePopover):
 * a click pins it open, and with `onHover` the pointer or the focus opens
 * it too. Escape closes it and gives the focus back to its control
 * (`data-title-control`); a click outside closes it and, when the focus was
 * in it and the click focused nothing, gives the keyboard back to the
 * terminal. One card of the title row is open at a time (titleCard), and
 * none opens by hover or focus while a detail panel is open under the row.
 */
function useTitlePopover(onHover: boolean) {
  const id = useId()
  const refocus = useContext(TitleRowRefocus)
  const pinned = useRef(false)
  // Focus given back by Escape is not a reason to open again.
  const returning = useRef(false)
  const { open, setOpen, rootRef } = usePopover<HTMLSpanElement>({
    // Escape is caught for every title-row card in one place (titleCard), whatever has the focus.
    escape: false,
    onClose: (_how, hadFocus) => {
      pinned.current = false
      if (hadFocus) setTimeout(() => { if (document.activeElement === document.body) refocus() }, 0)
    },
  })
  const close = useCallback(() => { pinned.current = false; setOpen(false) }, [setOpen])
  const escape = () => {
    const hadFocus = !!rootRef.current?.contains(document.activeElement)
    close()
    if (!hadFocus) return
    returning.current = true
    rootRef.current?.querySelector<HTMLElement>('[data-title-control]')?.focus()
    returning.current = false
  }
  useOneTitleCard(id, open, close, escape)
  const focusInside = () => !!rootRef.current?.contains(document.activeElement)
  const wrap = {
    ref: rootRef,
    onMouseEnter: () => { if (onHover && !detailHoldsTitleRow()) setOpen(true) },
    onMouseLeave: () => { if (onHover && !pinned.current && !focusInside()) setOpen(false) },
    onFocus: () => { if (onHover && !returning.current && !detailHoldsTitleRow()) setOpen(true) },
    onBlur: (event: FocusEvent<HTMLElement>) => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null) && !pinned.current) close()
    },
  }
  const toggle = () => {
    if (open && pinned.current) close()
    else { pinned.current = true; setOpen(true) }
  }
  return { open, wrap, toggle, close, rootRef }
}

/**
 * A title-row control and its card: the one idiom for the cards of the
 * title row (resources, Services, the clock, the total). `control` draws the
 * control — mark it `data-title-control`, it gets the focus back on Escape;
 * `children` draws the card while it is open, under the control, on the
 * control's side (`align`). `hover` opens it under the pointer and on focus
 * too; without it, a click opens it. With `onActivate` the click is not
 * the card's: the card closes and `onActivate` runs with the control (a
 * square that opens its detail panel). Menus of items use Float instead.
 */
export function TitlePopover({ label, hover = false, align = 'left', wide = false, className = '', control, onActivate, children, ...data }: {
  label: string; hover?: boolean; align?: 'left' | 'right'; wide?: boolean; className?: string
  control: (open: boolean, toggle: () => void) => ReactNode; onActivate?: (control: HTMLElement | null) => void; children: () => ReactNode
} & DataAttributes) {
  const { open, wrap, toggle, close, rootRef } = useTitlePopover(hover)
  const activate = onActivate ? () => {
    close()
    onActivate(rootRef.current?.querySelector<HTMLElement>('[data-title-control]') ?? null)
  } : toggle
  // Inside the window, also a small one: the card moves in from a side it
  // would cross, and one taller than the room under the row scrolls.
  const cardRef = useRef<HTMLDivElement>(null)
  const [fit, setFit] = useState<{ shift: number; height?: number }>({ shift: 0 })
  useLayoutEffect(() => {
    if (!open) { setFit({ shift: 0 }); return }
    const place = () => {
      const card = cardRef.current
      if (!card) return
      const box = card.getBoundingClientRect()
      const left = box.left - (Number(card.dataset.shift) || 0)
      const view = document.documentElement
      setFit({ shift: cardShift(left, box.width, view.clientWidth), height: cardHeight(box.top, view.clientHeight) })
    }
    place()
    window.addEventListener('resize', place)
    return () => window.removeEventListener('resize', place)
  }, [open])
  const { shift, height } = fit
  return (
    <span data-nodrag className={`relative inline-flex ${className}`} {...data} {...wrap}>
      {control(open, activate)}
      {open && (
        <div ref={cardRef} role="group" aria-label={label} data-nodrag data-title-card data-shift={shift || undefined}
          style={{ transform: shift ? `translateX(${shift}px)` : undefined, maxHeight: height }} onDoubleClick={(event) => event.stopPropagation()}
          onWheel={hover ? (event) => {
            // A card that opened under the pointer covers the terminal: the wheel there closes it and
            // goes on to the terminal underneath, its first step by the same path as the next ones.
            // A card taller than the window scrolls itself.
            if (!event.deltaY || event.ctrlKey || event.shiftKey) return
            if (event.currentTarget.scrollHeight > event.currentTarget.clientHeight) return
            const terminal = document.elementsFromPoint(event.clientX, event.clientY).find((element) => element.closest('.aqua-screen .xterm'))
            if (!terminal) return
            event.stopPropagation()
            close()
            terminal.dispatchEvent(new WheelEvent('wheel', event.nativeEvent))
          } : undefined}
          className={`absolute top-full ${align === 'left' ? 'left-0' : 'right-0'} z-[60] m-0 grid overflow-y-auto ${wide ? 'w-[280px]' : 'w-[190px]'} gap-4 rounded-input border border-border-default bg-base p-8 text-11 text-primary shadow-md`}>
          {children()}
        </div>
      )}
    </span>
  )
}

/** Arrow keys walk a menu's items, as in any menu (Float, the clock card's zone rows). */
export function walkItems(e: ReactKeyboardEvent<HTMLElement>) {
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
  const items = [...e.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"],[role="menuitemradio"],[role="option"]')]
  const i = items.indexOf(document.activeElement as HTMLElement)
  const next = items[(i + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]
  next?.focus()
  e.preventDefault()
}

/** A floating menu's frame: one shadow, the app's surface. */
export function Float({ label, children, className = '', style }: { label: string; children: ReactNode; className?: string; style?: React.CSSProperties }) {
  return (
    <div role="menu" aria-label={label} className={`absolute z-[40] rounded-[10px] p-6 flex flex-col aq-fade ${className}`}
      style={{ background: 'var(--bg-base)', border: '1px solid var(--border-default)', boxShadow: 'var(--shadow-lg)', ...style }}
      onKeyDown={walkItems}>
      {children}
    </div>
  )
}

/** A menu's row; `role="option"` when the menu is a combobox's popup (a filter field's list). */
export function Item({ onClick, children, quiet = false, autoFocus, role = 'menuitem' }: { onClick: () => void; children: ReactNode; quiet?: boolean; autoFocus?: boolean; role?: 'menuitem' | 'option' }) {
  return (
    <button type="button" role={role} aria-selected={role === 'option' ? false : undefined} autoFocus={autoFocus} data-nodrag className={`aq-row px-8 h-[26px] text-12 ${quiet ? 'aq-ink3' : ''}`} onClick={onClick}>
      {children}
    </button>
  )
}

/** The eight lane colours as a radio group. */
export function Colours({ value, onPick }: { value: number; onPick: (n: number) => void }) {
  return (
    <div className="flex gap-6 px-2" role="radiogroup" aria-label={t('Colour')}>
      {[1, 2, 3, 4, 5, 6, 7, 8].map((n) => (
        <button key={n} type="button" role="radio" aria-checked={value === n} aria-label={t('Colour {n}', { n })} data-nodrag onClick={() => onPick(n)}
          className="w-[18px] h-[18px] rounded-full inline-flex items-center justify-center"
          style={{ background: lane(n), outline: value === n ? '2px solid var(--text-primary)' : undefined, outlineOffset: 2 }}>
          {value === n && <Check size={10} style={{ color: 'var(--bg-base)' }} />}
        </button>
      ))}
    </div>
  )
}

/** A name and a colour: a new group, or a group's own menu. */
export function GroupForm({ initial, submit, onSubmit }: { initial?: { name: string; color: number }; submit: string; onSubmit: (name: string, color: number) => void }) {
  const [name, setName] = useState(initial?.name ?? '')
  const [color, setColor] = useState(initial?.color ?? 3)
  const ok = name.trim().length > 0
  return (
    <form className="flex flex-col gap-8 p-4" onSubmit={(e) => { e.preventDefault(); if (ok) onSubmit(name.trim(), color) }}>
      <input autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder={t('Group name')} aria-label={t('Group name')} maxLength={40}
        className="h-[26px] px-8 rounded-[6px] text-12 outline-none" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border-default)', color: 'var(--text-primary)' }} />
      <Colours value={color} onPick={setColor} />
      <button type="submit" className="aq-btn solid self-start" disabled={!ok} style={{ opacity: ok ? 1 : 0.5 }}>{submit}</button>
    </form>
  )
}

/** A group's menu: name and colour, detach, sleep or wake, remove (the chats go back to their projects). */
export function GroupMenu({ ws, onEdit, onRemove, onDetach, onSleep, asleep, canSleep, onClose, style }: {
  ws: Workspace; onEdit: (name: string, color: number) => void; onRemove: () => void; onDetach: () => void
  onSleep: (asleep: boolean) => void; asleep: boolean; canSleep: boolean; onClose: () => void; style?: React.CSSProperties
}) {
  const back = [...new Set(ws.sessions.map((s) => s.project).filter(Boolean))]
  return (
    <Float label={`${t('Group')} ${ws.name}`} className="w-[280px]" style={style}>
      <div className="flex items-center gap-6 px-6 py-2"><b className="text-12">{t('Group')}</b>
        <button type="button" className="aq-btn icon ml-auto" aria-label={t('Close')} onClick={onClose}><X size={12} /></button></div>
      <GroupForm initial={{ name: ws.name, color: ws.color }} submit={t('Save')} onSubmit={(n, c) => { onEdit(n, c); onClose() }} />
      <Item onClick={() => { onDetach(); onClose() }}><ExternalLink size={12} />{t('Detach the workspace')}</Item>
      {canSleep && <Item onClick={() => { onSleep(!asleep); onClose() }}>{asleep ? <><Sun size={12} />{t('Wake the workspace')}</> : <><Moon size={12} />{t('Sleep the workspace')}</>}</Item>}
      <Item onClick={() => { onRemove(); onClose() }}><X size={12} />{back.length ? t('Remove the group; the chats go back to {where}', { where: back.join(', ') }) : t('Remove the group')}</Item>
    </Float>
  )
}

/** A tile in the workspace level: the terminal's screen as still text, read every few seconds while shown. */
export function Tile({ s, on, current, onPick }: { s: AquaSession; on: boolean; current: boolean; onPick: () => void }) {
  const ping = usePingDescription(s)
  const snap = useSnapshot(s, on)
  const lines = (snap.data ?? '').replace(/\s+$/, '').split('\n').slice(-9).join('\n')
  const waiting = waitsForYou(s)
  const stateLabel = s.stall && !waiting ? STALL_WORD[s.stall.code] : SHOWN_WORD[shownOf(s)]
  return (
    <button type="button" data-nodrag onClick={onPick} aria-current={current} aria-label={[s.label, stateLabel, ping].filter(Boolean).join(' · ')}
      className="flex flex-col min-w-0 rounded-[8px] overflow-hidden text-left"
      style={{ border: `1px solid ${current ? 'var(--brand)' : 'var(--border-default)'}`, boxShadow: waiting ? 'inset 3px 0 0 var(--status-amber)' : undefined, background: 'var(--term-ground)' }}>
      <span className="h-[24px] shrink-0 flex items-center gap-6 px-8 text-12" style={{ background: 'var(--bg-surface)', color: 'var(--text-primary)' }}>
        <Dot s={s} /><span className="truncate flex-1">{s.label}</span><PingMark sessions={[s]} /><RoleIcon s={s} />
      </span>
      <pre className="m-0 flex-1 min-h-0 overflow-hidden px-8 py-6 font-mono text-[10.5px] leading-snug whitespace-pre" style={{ color: 'var(--term-muted)' }}>
        {s.backend !== 'tmux' ? t('No snapshot: this terminal is not kept in tmux.') : snap.isLoading ? '' : lines || ' '}
      </pre>
    </button>
  )
}

export function FailedRestoreScreen({ session, visible }: { session: AquaSession; visible: boolean }) {
  const { data } = useSnapshot(session, visible)
  return (
    <pre className="m-0 h-full overflow-auto whitespace-pre-wrap px-12 py-8 font-mono text-12" style={{ background: 'var(--term-ground)', color: 'var(--term-text)' }}>
      {data || session.restore_reason}
    </pre>
  )
}

function ServiceList({ services }: { services: ServiceStatus[] }) {
  const reasons: Record<string, string> = {
    socket_missing: t('The control socket is missing.'),
    socket_refused: t('The control socket refused the connection.'),
    socket_denied: t('Access to the control socket was denied.'),
    socket_unreachable: t('The control socket could not be reached.'),
    socket_protocol: t('The control socket did not accept a WebSocket connection.'),
    socket_unsupported: t('This system does not support the control socket.'),
    socket_reachable: t('The control socket accepts WebSocket connections.'),
    terminal_lost: t('The terminal was lost. Restore all can restart it.'),
    no_command: t('The lost terminal has no saved command.'),
    restore_failed: t('The restart failed.'),
    sleeping: t('The tab was put to sleep.'),
    process_stopped: t('No service process is running in this tab.'),
    process_running: t('The process is running in its tab.'),
  }
  return (
    <ul className="m-0 p-0 list-none flex flex-col gap-8 max-h-[32vh] overflow-auto">
      {services.map((service) => (
        <li key={service.id} className="text-12 min-w-0">
          <div className="flex items-center gap-8">
            <span className="font-medium truncate" title={service.label}>{service.label}</span>
            <span style={{ color: service.state === 'up' ? 'var(--status-green)' : 'var(--status-amber)' }}>
              {service.state === 'up' ? t('Up') : t('Down')}
            </span>
          </div>
          <div className="aq-ink2 break-words">{service.error || reasons[service.reason] || t('Service status unavailable.')}</div>
          {service.terminal_fallback && <div className="aq-ink2">{t('Delivery tries the terminal when a live tab is available.')}</div>}
        </li>
      ))}
    </ul>
  )
}

const serviceCardClass = 'absolute right-16 top-[76px] z-[45] w-[440px] max-w-[calc(100%-32px)] rounded-[12px] p-12 flex flex-col gap-8 aq-fade'
const serviceCardStyle = { background: 'var(--bg-base)', border: '1px solid var(--border-default)', boxShadow: 'var(--shadow-lg)' }

/** The Services button of the title row and its card. */
export function ServicesMenu({ services }: { services: ServiceStatus[] }) {
  const down = services.filter((service) => service.state === 'down').length
  return (
    <TitlePopover label={t('Services')} wide data-services-menu control={(open, toggle) => (
      <button type="button" data-nodrag data-title-control data-title-action data-services-switch className="aq-btn line shrink-0"
        aria-label={t('Services')} aria-expanded={open} title={t('Services')}
        aria-description={down ? t('{n} down', { n: down }) : undefined} onClick={toggle}>
        <Server size={13} />
        {down > 0 && <span data-title-action-label className="text-11 font-semibold" style={{ color: 'var(--status-amber)' }}>{down}</span>}
      </button>
    )}>
      {() => <><b>{t('Services')}</b><ServiceList services={services} /></>}
    </TitlePopover>
  )
}

/** After the laptop restarted: the terminals that ended without being put to sleep, and the actions that bring them back. */
export function RestoreCard({ rows, results, progress, failedRequest, running, services, onRun, onActive, onClose }: {
  rows: RestoreRow[]; results: RestoreResult[] | null; progress?: RestoreProgress | null; failedRequest: boolean
  running: boolean; services?: ServiceStatus[]; onActive?: () => void; onRun: () => void; onClose: () => void
}) {
  const finished = progress?.results ?? results
  const pending = finished?.filter((r) => !r.ok && r.status !== 'skipped') ?? []
  const facts = new Map(rows.map(row => [row.id, row]))
  const completed = new Set(finished?.map((r) => r.id))
  const visible = [...(finished ?? []), ...(running || !finished ? rows.filter((r) => !completed.has(r.id))
    .map((r) => ({ id: r.id, label: r.label, ok: false, status: 'pending' as const })) : [])]
  const canRetry = failedRequest || !results || pending.some((r) => r.status !== 'waiting') || !!finished?.some(r => r.status === 'skipped')
  return (
    <div role="status" className={serviceCardClass} style={onActive ? { ...serviceCardStyle, width: 560, maxHeight: 'calc(100% - 92px)', overflow: 'auto' } : serviceCardStyle}>
      <div className="flex items-center gap-10">
        <RotateCcw size={16} style={{ color: 'var(--brand)' }} aria-hidden />
        <b className="text-13">{running ? t('Restoring…') : failedRequest || pending.length ? t('Restore needs attention')
          : results?.length ? results.every(r => r.status === 'skipped') ? t('All terminals skipped') : t('Restored') : tn(rows.length, '{n} terminal ended without being put to sleep', '{n} terminals ended without being put to sleep')}</b>
        {canRetry && !onActive && <button type="button" className="aq-btn solid ml-auto" disabled={running} onClick={onRun}>{t('Restore all')}</button>}
        <button type="button" className={`aq-btn icon ${canRetry && !onActive ? '' : 'ml-auto'}`} aria-label={t('Close')} onClick={onClose}><X size={12} /></button>
      </div>
      {canRetry && onActive && <RestoreActions rows={rows} running={running} onRun={onRun} onActive={onActive} />}
      {failedRequest && <span className="text-12" style={{ color: 'var(--status-red)' }}>{t('Restore did not run')}</span>}
      {progress?.current && <span className="text-12 aq-ink2">
        {t('{done} of {total} checked · {tab}', { done: progress.results.length, total: progress.total, tab: progress.current })}
      </span>}
      {!running && !results && <span className="text-12 aq-ink2">{t('The layout is kept; nothing runs. Sleeping chats stay asleep.')}</span>}
      <ul className="m-0 p-0 list-none grid grid-cols-2 gap-x-16 gap-y-2">
        {visible.map((r) => {
          const skipped = r.status === 'skipped'
          const caption = restoreCaption(facts.get(r.id), r, !!onActive)
          const waiting = skipped || r.status === 'pending' || r.status === 'waiting'
          const color = waiting ? 'var(--text-tertiary)' : r.ok ? 'var(--status-green)' : 'var(--status-red)'
          return (
            <li key={r.id} className="flex flex-wrap items-center gap-6 text-11 font-mono min-w-0">
              <span style={{ color }} aria-label={skipped ? undefined : waiting ? t('waiting') : r.status === 'already_open' ? t('Already open') : r.ok ? t('restored') : t('failed')}>
                {skipped ? '–' : waiting ? (running ? '…' : '·') : r.ok ? '✓' : '✕'}</span>
              <span className="truncate aq-ink2" title={r.label}>{r.label || r.id}</span>
              {caption && <span className="truncate" title={caption}>{caption}</span>}
              {onActive && !r.ok && <WorkspaceState check={facts.get(r.id)?.workspace_check} />}
            </li>
          )
        })}
      </ul>
      {pending.map((r) => (
        <span key={r.id} className="text-12" style={{ color: r.status === 'waiting' ? 'var(--text-tertiary)' : 'var(--status-red)' }}>
          {r.label || r.id}: {restoreError(r.error) || (r.status === 'waiting' ? t('Waiting for input') : t('it did not come back'))}
        </span>
      ))}
      {services?.length ? (
        <section aria-label={t('Services')} className="flex flex-col gap-8 border-t border-border-subtle pt-8">
          <h2 className="m-0 text-12">{t('Services')}</h2>
          <ServiceList services={services} />
        </section>
      ) : null}
    </div>
  )
}

/** The groups a chat can move to, and the way back to its project. */
export function moveTargets(s: AquaSession, groups: Group[] | null) {
  return (groups ?? []).filter((g) => g.id !== s.group && (g.project === undefined || g.project === s.project))
}
