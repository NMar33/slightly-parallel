/**
 * The board's toolbar: the layer switcher (My board | Agent board), the
 * Agent board origin filter (All | Human | Agent) with its Internal count,
 * the task count, the view switches (descriptions, copy, links, today only,
 * important only, think, #easy), the film, the column picker and the board
 * layout view (Columns | Swim lanes).
 */

import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Clapperboard, ClipboardCheck, Settings2 } from 'lucide-react'
import { Segmented } from '../../../../components/Segmented'
import { persistPref, readPref } from '../../../../lib/uiPrefs'
import type { BoardLayer, KanbanView, OriginFilter } from '../model'
import { SwitchChip } from './controls'
import { KanbanInfo } from './dialogs'
import { t } from '../../../../i18n/scope/project'

const TOOLBAR_ICON_PX = 13

/** Two remembered switches (descriptions, copy) and four momentary lenses. */
export function useBoardSwitches() {
  const [showDesc, setShowDesc] = useState(() => readPref('sp-kanban-desc') === '1')
  const [copyMode, setCopyMode] = useState(() => readPref('sp-kanban-copy') === '1')
  const toggleDesc = () => {
    setShowDesc(!showDesc)
    persistPref('sp-kanban-desc', showDesc ? '0' : '1')
  }
  const toggleCopy = () => {
    setCopyMode(!copyMode)
    persistPref('sp-kanban-copy', copyMode ? '0' : '1')
  }
  const [onlyRemembered, setOnlyRemembered] = useState(false)
  const [onlyToday, setOnlyToday] = useState(false)
  const [onlyThink, setOnlyThink] = useState(false)
  const [onlyEasy, setOnlyEasy] = useState(false)
  return {
    showDesc, toggleDesc, copyMode, toggleCopy,
    onlyToday, toggleOnlyToday: () => setOnlyToday((v) => !v),
    onlyRemembered, toggleOnlyRemembered: () => setOnlyRemembered((v) => !v),
    onlyThink, toggleOnlyThink: () => setOnlyThink((v) => !v),
    onlyEasy, toggleOnlyEasy: () => setOnlyEasy((v) => !v),
  }
}

export function BoardToolbar({
  sw, linksMode, toggleLinks, tasksN, todayN, projectCode, view, onView, onColumns,
  layer, onLayer, originFilter, onOriginFilter, internalCount, handoverTo,
}: {
  sw: ReturnType<typeof useBoardSwitches>
  linksMode: boolean
  toggleLinks: (on: boolean) => void
  tasksN: number
  todayN: number
  projectCode: string
  view: KanbanView
  onView: (v: KanbanView) => void
  onColumns: () => void
  layer: BoardLayer
  onLayer: (layer: BoardLayer) => void
  originFilter: OriginFilter
  onOriginFilter: (filter: OriginFilter) => void
  internalCount: number
  /** The Control Center of this board: its project, or all of them for a board of several. */
  handoverTo: string
}) {
  const activeView: 'classic' | 'lanes' = view === 'lanes' ? 'lanes' : 'classic'
  return (
    <div className="flex items-center gap-8 flex-wrap">
      <span className="text-11 uppercase tracking-wide text-tertiary font-mono">{t('Kanban')}</span>
      <KanbanInfo />
      <Segmented
        label={t('Board layer')}
        shape="pill"
        value={layer}
        onChange={onLayer}
        options={[
          ['my', 'My board'],
          ['agent', 'Agent board'],
        ]}
      />
      {layer === 'agent' && (
        <>
          <Segmented
            label={t('Task origin')}
            shape="pill"
            value={originFilter}
            onChange={onOriginFilter}
            options={[
              ['all', 'All'],
              ['human', 'Human'],
              ['agent', 'Agent'],
            ]}
          />
          <span
            className="text-10 font-mono text-tertiary bg-elevated px-8 py-2 rounded-pill border border-border-subtle"
            title={t('Internal agent tasks (hidden from My board and From agents)')}
          >
            Internal · {internalCount}
          </span>
        </>
      )}
      <span className="text-11 text-tertiary font-mono">{tasksN} {t('tasks')}</span>

      <div className="ml-auto flex items-center gap-4 flex-wrap">
        <SwitchChip
          on={sw.showDesc}
          onToggle={sw.toggleDesc}
          label={t('desc')}
          title={t('Show each task\'s description on its card')}
        />
        <SwitchChip
          on={sw.copyMode}
          onToggle={sw.toggleCopy}
          label={t('copy')}
          title={t('Show copy buttons and the handle that moves a whole column')}
        />
        <SwitchChip
          on={linksMode}
          onToggle={() => toggleLinks(!linksMode)}
          label={t('links')}
          title={t('Show lines between linked tasks. To link, click a card\'s link button, then another card.')}
        />
        <SwitchChip
          on={sw.onlyToday}
          onToggle={sw.toggleOnlyToday}
          label={`☀${todayN ? ` ${todayN}` : ''}`}
          title={t('Ctrl-click a card to add it to Today')}
        />
        <SwitchChip
          on={sw.onlyRemembered}
          onToggle={sw.toggleOnlyRemembered}
          label="★"
          title={t('Show only important tasks (★)')}
        />
        <SwitchChip
          on={sw.onlyThink}
          onToggle={sw.toggleOnlyThink}
          label={t('think')}
          title={t('Show only the tasks marked «think»: yours to think through')}
        />
        <SwitchChip
          on={sw.onlyEasy}
          onToggle={sw.toggleOnlyEasy}
          label="#easy"
          title={t('Show only tasks marked #easy')}
        />
      </div>
      <Link
        to={handoverTo}
        aria-label={t('Control Center')}
        title={t('What waits for your decision')}
        className="h-20 w-20 inline-flex items-center justify-center rounded-pill text-tertiary hover:text-primary hover:bg-hover transition-colors"
      >
        <ClipboardCheck size={TOOLBAR_ICON_PX} aria-hidden />
      </Link>
      <Link
        to={`/timelapse#project=${encodeURIComponent(projectCode)}`}
        aria-label={t('Timelapse')}
        title={t("Replay {project} as a film", { project: projectCode })}
        className="h-20 w-20 inline-flex items-center justify-center rounded-pill text-tertiary hover:text-primary hover:bg-hover transition-colors"
      >
        <Clapperboard size={TOOLBAR_ICON_PX} aria-hidden />
      </Link>
      <button
        type="button"
        onClick={onColumns}
        aria-label={t('Board columns')}
        title={t('Choose which columns this board shows')}
        className="h-20 w-20 inline-flex items-center justify-center rounded-pill text-tertiary hover:text-primary hover:bg-hover transition-colors"
      >
        <Settings2 size={TOOLBAR_ICON_PX} aria-hidden />
      </button>
      <Segmented
        label={t('Board view')}
        shape="pill"
        value={activeView}
        onChange={onView}
        options={[
          ['classic', 'Columns'],
          ['lanes', 'Swim lanes'],
        ]}
      />
    </div>
  )
}
