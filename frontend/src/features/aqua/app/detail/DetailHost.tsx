/**
 * The detail window over the terminal (detailStore): a sheet hanging from
 * the title row across the window's whole width, as the limit panel and
 * Handovers lie in it, its content centred up to SHEET_MAX_WIDTH; under
 * it, the app's scrim over the rest of the terminal. The title row stays
 * live above it, the terminal runs on underneath. The sheet is as tall
 * as its content, down to the window's bottom at most, as Handovers. Modal, as the window's other views over the terminal
 * (the limit panel, Handovers): the keyboard stays in the sheet, Escape
 * closes it and never reaches the terminal (the title row's one Escape
 * rule, titleCard), a dialog open inside it closes first.
 *
 * Each panel is a module of its own, loaded the first time it opens; a
 * closed panel renders nothing, so it mounts no query and no timer.
 */

import { Suspense, lazy, memo, useEffect, useRef, type ComponentType, type LazyExoticComponent } from 'react'
import { X } from 'lucide-react'

import { t } from '../../../../i18n/scope/aqua'
import { topDialog, useModalA11y } from '../../../project/useModalA11y'
import { useOneTitleCard } from '../titleCard'
import { closeDetail, settleDetail, useDetail, type DetailKind } from './detailStore'

/** What the window gives every panel. */
export interface DetailPanelProps {
  /** A chat picked in a panel: its terminal tab comes to the front, when it has one. */
  openChat: (agent: string) => void
  /** Has the agent a terminal tab `openChat` can bring forward? A panel draws the others as plain rows. */
  hasChat: (agent: string) => boolean
  /** A tab picked in a panel: it comes to the front and the panel closes. */
  openTab: (id: string) => void
  /** The tab in front of the window ('' for none). */
  front: string
}

interface PanelEntry { title: () => string; Panel: LazyExoticComponent<ComponentType<DetailPanelProps>> | ComponentType<DetailPanelProps> }
export type DetailPanels = Partial<Record<DetailKind, PanelEntry>>

/** The panels built so far; a square whose kind has none keeps its click. */
const PANELS: DetailPanels = {
  resources: { title: () => t('System resources'), Panel: lazy(() => import('./ResourcesPanel')) },
  clock: { title: () => t('Calendar and time zones'), Panel: lazy(() => import('./ClockPanel')) },
  time: { title: () => t('Time'), Panel: lazy(() => import('./TimePanel')) },
  usage: { title: () => t('Usage'), Panel: lazy(() => import('./UsagePanel')) },
}

/** The widest the sheet's content gets: in a wider window it stays centred, the sheet itself spans the window. */
const SHEET_MAX_WIDTH = 960
/** Its name in the title row's one-card rule (titleCard). */
const DETAIL_CARD = 'detail'
const ignoreEscape = () => {}

/**
 * The host, mounted once in the window's frame under the title row (`top`).
 * It re-renders when a panel opens or closes; after a close it puts the
 * keyboard back: Escape to what opened the panel, else to the terminal
 * (`refocus`).
 */
export const DetailHost = memo(function DetailHost({ top, refocus, panels = PANELS, ...context }: {
  top: number; refocus: () => void; panels?: DetailPanels
} & DetailPanelProps) {
  const detail = useDetail()
  useEffect(() => {
    if (detail) return
    settleDetail((how, from) => {
      if (how === 'yield') return
      if (how === 'escape') from?.focus()
      // The square may be gone or hidden by now (a narrower window folds it away): then the terminal.
      if (how !== 'escape' || !from || document.activeElement !== from) refocus()
    })
  }, [detail, refocus])
  const entry = detail && panels[detail.kind]
  if (!detail || !entry) return null
  return <Sheet kind={detail.kind} entry={entry} top={top} context={context} />
})

function Sheet({ kind, entry, top, context }: { kind: DetailKind; entry: PanelEntry; top: number; context: DetailPanelProps }) {
  const ref = useRef<HTMLElement>(null)
  // The modal's focus and Tab; its Escape is the title row's rule's (below), which also leaves
  // alone an Escape that ends an input method's composition: the modal's own reading does nothing.
  useModalA11y(ref, ignoreEscape)
  useOneTitleCard(DETAIL_CARD, true, () => closeDetail('yield'), () => {
    // A dialog or menu opened inside the panel is on top: its Escape, not the panel's.
    if (topDialog() !== ref.current) return false
    closeDetail('escape')
  })
  const title = entry.title()
  const { Panel } = entry
  return (
    <div data-detail-host className="absolute inset-x-0 bottom-0 z-[30] flex items-start" style={{ top }}>
      <button type="button" tabIndex={-1} aria-label={t('Close')} className="absolute inset-0 cursor-default bg-scrim" onClick={() => closeDetail('dismiss')} />
      <section ref={ref} role="dialog" aria-modal="true" aria-label={title} data-detail={kind}
        className="relative flex max-h-full min-h-0 w-full flex-col overflow-hidden border-b border-border-subtle bg-base text-12 shadow-lg">
        <header className="shrink-0 border-b border-border-subtle bg-surface px-10 py-4">
          <div className="mx-auto flex items-center justify-between gap-4" style={{ maxWidth: SHEET_MAX_WIDTH }}>
            <h1 className="m-0 text-13 font-medium">{title}</h1>
            <button type="button" className="aq-btn icon" aria-label={t('Close')} title={t('Close')} onClick={() => closeDetail('dismiss')}><X size={14} /></button>
          </div>
        </header>
        <div data-detail-body className="aq-scroll min-h-0 flex-1 overflow-auto p-10">
          <div className="mx-auto" style={{ maxWidth: SHEET_MAX_WIDTH }}>
            <Suspense fallback={null}><Panel {...context} /></Suspense>
          </div>
        </div>
      </section>
    </div>
  )
}
