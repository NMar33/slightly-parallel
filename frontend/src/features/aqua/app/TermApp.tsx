/**
 * SP Aqua: Slightly Parallel's terminal window, at /term,
 * built from the design round's J (`../design/round3/J.tsx`) on real data.
 *
 * At rest it is an ordinary terminal: a title row (folds with alt+T or a
 * double click), the tab strip of the current workspace with the others
 * folded behind "+N", and the live terminal of the tab in front. The last
 * few tabs in front (KEEP_SCREENS) stay mounted, hidden, socket and all: a
 * switch back shows them in the same frame instead of a new xterm waiting on
 * a new tmux client to draw. Around it, on demand:
 *
 * - the sidebars (alt+[ and alt+]): workspaces, chats and servers on the
 *   left; the chat's messages, pins, branches and stats on the right. In
 *   the app's own window they can grow the window outward (the bridge's
 *   `grow`) or use space inside its current width; in a browser they
 *   open beside the terminal on whichever side the page has room (J's
 *   rule), and the terminal does not move;
 * - the overview (Ctrl+Shift+↑ out, Esc back in): the workspace as still
 *   text tiles, then every workspace — transform and opacity only;
 * - groups, sleep and wake, restore after a restart, detach into another
 *   window, typing ticks — each drawn only when the server has its route;
 * - the smart timer: the tab in front is the project being worked on while
 *   the window is in front with input (useWorkBeats, source "window"); the
 *   title row says today's time on its project and in all, and whether the
 *   timer counts (TimeSquare, after the clock: the day's total
 *   over the project's time; its card lists the time by project, with the
 *   Timer page one button away).
 *
 * `?detached=<id>` is a window of one chat; `?ws=<project or group>` a
 * window of one workspace.
 */

import type { WindowTab } from '../../agentops/windowViews'
import { keyOf, useMirrored, useTeamStrip, useWindowViews } from '../../agentops/projection'
import { GraphTab, ViewSwitch } from '../../agentops/TeamTabs'
import { Access } from '../../agentops/Access'
import { TeamGraph } from '../../agentops/TeamGraph'
import { OFFLINE_BAND_HEIGHT, OfflineBand, waitsForYou } from '../../terminal/stall'
import { persistPref, readPref, useWindowPref } from '../../../lib/uiPrefs'
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode, type MutableRefObject } from 'react'
import { useLocation } from 'react-router-dom'
import { ClipboardCheck, ChevronDown, ChevronRight, ChevronUp, History, LayoutGrid, ListX, Maximize, Menu, Minimize, Minus, PanelLeft, PanelRight, PanelsTopLeft, Plus, RotateCcw, Settings, SquareTerminal, Sun, X } from 'lucide-react'
import { smoothOn } from '../../terminal/smoothScroll'

import '../design/aqua.css'
import { Modal } from '../../../components/Modal'
import { DraftRecovery, ForceDeliveryNotice, useSavedDrafts } from '../../terminal/DraftRecovery'
import { Screen } from '../../terminal/Screen'
import { MessageLayer } from '../../terminal/messageMenu/MessageMenu'
import { PYWINPTY, useTerminalActions, useTerminalStatus } from '../../../lib/terminal'
import type { MsgMark } from '../../../lib/pins'
import { useMsgMarkActions } from '../../../lib/pins'
import { readActionSessions, sendTyping, useAquaActions, useGroups, useRestoreNeeded, useServices, useSessions, type RestoreResult } from './api'
import { observeAgentTerminal, type AgentTerminalTarget, hasNativeDashboard, isNative, observeFullscreen, openWindow, post, setDashboardView } from './bridge'
import { agentTerminals, readAgentResume, readAgentTerminals, type AgentResumePreview } from './agentTerminals'
import { DashboardRecord, useDashboard } from './dashboard'
import Handover from '../../handover/Handover'
import {
  LW, RW, chordOf, deriveWorkspaces, formatErrorClock, lastTabIn, rememberTab, detachUrl, fitSidebarWidths, foldTabs, groupWs, isAsleep, nextWaiting, parseView, placeSide, projectWs,
  cycleLevel, moveTab, orderedTabs, resolveWs, roleOf, seatBoth, stepIn, stepOut, tabSections, tilesOf, widths, wsIdOf,
  type AquaSession, type LastTabs, type Level, type Seats, type Side, type Workspace,
} from './model'
import { AllLevel, GAP, HEAD, PAD, TILE_H, WsLevel } from './overview'
import { FailedRestoreScreen, Float, GroupForm, GroupMenu, Item, RestoreCard, ServicesMenu, Swatch, lane, moveTargets } from './parts'
import { enrolledTabs, PingAgents } from './PingMark'
import { usePingStatuses } from '../../agents/pingStatuses'
import { LeftSidebar, RightSidebar, type RightTab } from './sidebars'
import { ResourceMeter } from './ResourceMeter'
import { UsageSquare } from './UsageSquare'
import { TitleClock } from './Clock'
import { TitleRowRefocus, titleCardOpen } from './titleCard'
import { DetailHost } from './detail/DetailHost'
import { closeDetail, useDetail } from './detail/detailStore'
import { TypingBatcher } from './typing'
import { useWorkBeats } from '../../time/beats'
import { TimeSquare } from './timer'
import { useWindowScheme } from './scheme'
import { terminalLimitPending, useTerminalLimit } from '../../../lib/terminalLimit'
import { TerminalLimitPanel } from './TerminalLimitPanel'
import { useWindowPreferences, WindowSettings } from './WindowSettings'
import { HealthLayer, HealthTint, useHealthEdge, useHealthRuntime } from './health'
import { TimerCalls, TimerSlot } from './timermodes/TimerModes'
import { factsOf, noteOscTitle, tabTitle, useNamed, useOscTitles, useTabInfo } from './tabs/facts'
import { StripTab, useAltHeld } from './tabs/Tab'
import { refreshStripFromServer } from './tabs/strip'
import { PlusButton, agentOf, offeredAgents, useInstalledAgents, type AgentCmd, type PlusProps } from './tabs/Plus'
import { NewChatPage, startOptions } from './pages/NewChatPage'
import { AgentsPage } from './pages/AgentsPage'
import { guarded } from './pages/batch'
import { useResumeMany } from './pages/useResumeMany'
import { ClosePage } from './pages/ClosePage'
import { useCloseMany } from './pages/useCloseMany'
import type { InputLine } from './pages/closeList'
import { liveFromSession, type Live } from './pages/agentsList'
import { getJson } from '../../../lib/getJson'
import { SETTINGS_CHANNEL } from '../../../lib/settings'
import {
  fetchChatMemory,
  modeToEnabled,
  setChatMemoryMode,
  type ChatMemoryResponse,
  type MemoryChoiceMode,
} from '../../chats/chatMarkup'
import { pingDraftWait } from '../../agents/PingStatus'
import { useWaitingMessages, type WaitingMessage } from '../../../lib/waitingMessages'
import { t, tc, tn } from '../../../i18n/scope/aqua'

const ViewMenu = lazy(() => import('../../agentops/ViewMenu'))
const MirrorScreen = lazy(() => import('../../agentops/MirrorScreen'))
const CLOCK_REFRESH_INTERVAL_MS = 30_000
const CHAT_LAYOUT_SETTLE_MS = 260
const NOTICE_DURATION_MS = 2600
const WINDOW_RESIZE_ACK_TIMEOUT_MS = 500

type Status = NonNullable<ReturnType<typeof useTerminalStatus>['data']>
/** A page that opens as a tab of the window. */
type PageKind = 'new' | 'agents' | 'close' | `team:${string}`

const BAR = 34
const BAR_FOLDED = 12
const STRIP = 32
const INSET = 6
/**
 * The app's own window buttons (minimise, fullscreen, close): three 24 px
 * buttons 1 px apart, as the row's narrowest spacing, and 2 px before them. They stand
 * outside the title row's controls, so the controls' container (aqua.css,
 * aqua-title) measures the same room in the app's window as in a browser
 * tab, and one set of thresholds holds for both.
 */
const WINDOW_BUTTONS_W = 3 * 24 + 2 * 1 + 2
/** In a browser, the window stands on the page with this margin. */
const MARGIN = 24
const ACTIVE_KEY = 'sp-aqua-active'
const WORKSPACE_KEY = 'sp-aqua-workspace'
/**
 * Terminals kept mounted: the tab in front and the ones last in front before
 * it. A switch to one of them is a CSS change, no reconnect. Each
 * costs one xterm and one socket (the window's bench: desktop/e2e/bench).
 */
export const KEEP_SCREENS = 4
/** The tab last in front in each workspace: a workspace opens on it again. */
const WS_TABS_KEY = 'sp-aqua-ws-tabs'
const COLLAPSED_GROUPS_KEY = 'sp-aqua-collapsed-tab-groups'
const TAB_ORDER_KEY = 'sp-aqua-tab-order'
/** A quiet button on the terminal's dark ground, in either theme. */
const ON_TERM = { color: 'var(--term-text)', borderColor: 'var(--term-muted)' }
const MOTION_KEY = 'sp-aqua-motion'
const SIDEBAR_MODE_KEY = 'sp-aqua-sidebar-mode'
type SidebarMode = 'outward' | 'inward'
/** The levels' breadcrumb row. */
const CRUMB = 28

function parseLastTabs(raw: string | null): LastTabs {
  try {
    const value = JSON.parse(raw ?? '{}')
    return value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(Object.entries(value).filter(([, id]) => typeof id === 'string')) as LastTabs : {}
  } catch { return {} }
}

function parseTabOrder(raw: string | null): Record<string, string[]> {
  try {
    const value: unknown = JSON.parse(raw ?? '{}')
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
    return Object.fromEntries(Object.entries(value).filter(([, ids]) =>
      Array.isArray(ids) && ids.every((id) => typeof id === 'string')))
  } catch { return {} }
}

function parseCollapsedGroups(raw: string | null): string[] {
  try {
    const value: unknown = JSON.parse(raw ?? '[]')
    return Array.isArray(value) ? value.filter((id): id is string => typeof id === 'string') : []
  } catch { return [] }
}

function parseMotion(raw: string | null): boolean {
  try {
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return true
  } catch { /* no matchMedia */ }
  return raw === 'instant'
}

const encodeMotion = (instant: boolean) => instant ? 'instant' : 'fluid'
const parseSidebarMode = (raw: string | null): SidebarMode => raw === 'inward' ? 'inward' : 'outward'

/** The page without the app's sidebar and top bar: a terminal window of its own. */
type RestoreFocus = MutableRefObject<(() => void) | null>

export function TermApp({ restoreFocus }: { restoreFocus?: RestoreFocus } = {}) {
  const st = useTerminalStatus()
  const line = (text: ReactNode) => (
    <div className="aq fixed inset-0 flex items-center justify-center p-24" data-v="j" style={{ background: 'var(--bg-base)' }}>
      <p role="status" className="m-0 text-13" style={{ color: 'var(--text-secondary)' }}>{text}</p>
    </div>
  )
  if (st.isError) return line(t('Slightly Parallel did not answer: {error}', { error: st.error instanceof Error ? st.error.message : String(st.error) }))
  if (!st.data) return line('')
  if (st.data.supported === false) {
    return line(<>{t('The terminal needs the pywinpty package. Install it, then restart Slightly Parallel:')} <code className="font-mono px-4 rounded-[4px]" style={{ background: 'var(--bg-hover)' }}>{PYWINPTY}</code></>)
  }
  if (!st.data.enabled) {
    return line(<>{t('The terminal is off. Turn it on:')} <code className="font-mono px-4 rounded-[4px]" style={{ background: 'var(--bg-hover)' }}>python3 sp.py terminal on</code></>)
  }
  return <AquaWindow status={st.data} restoreFocus={restoreFocus} />
}

/** Now, in ms, read again every 30 s: the minutes a chat waited move on. */
function useMinuteClock() {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const h = setInterval(() => setNow(Date.now()), CLOCK_REFRESH_INTERVAL_MS)
    return () => clearInterval(h)
  }, [])
  return now
}

function useViewport() {
  const read = () => ({ w: typeof window !== 'undefined' ? window.innerWidth : 1280, h: typeof window !== 'undefined' ? window.innerHeight : 800 })
  const [vp, setVp] = useState(read)
  useEffect(() => {
    const on = () => setVp(read())
    window.addEventListener('resize', on)
    return () => window.removeEventListener('resize', on)
  }, [])
  return vp
}

type Menu =
  | null
  | { kind: 'tab'; id: string; x: number; form?: 'group' | 'rename' }
  | { kind: 'tabSelection'; ws: string; ids: string[]; x: number; naming?: boolean }
  | { kind: 'others' }
  | { kind: 'group'; ws: string }
  | { kind: 'tabGroup'; id: string; x: number }
  | { kind: 'keys' }

function AquaWindow({ status, restoreFocus }: { status: Status; restoreFocus?: RestoreFocus }) {
  const location = useLocation()
  const view = useMemo(() => parseView(location.search), [location.search])
  const { sessions, loaded, canSleep, networkDownSince } = useSessions()
  const { data: waiting } = useWaitingMessages()
  const waitingByAgent = useMemo(() => {
    const groups = new Map<string, WaitingMessage[]>()
    for (const message of waiting?.messages ?? []) {
      const rows = groups.get(message.to_agent)
      if (rows) rows.push(message)
      else groups.set(message.to_agent, [message])
    }
    return groups
  }, [waiting])
  const groupsQ = useGroups()
  const groups = groupsQ.data ?? null
  const canGroup = Array.isArray(groupsQ.data)
  const projects = useMemo(() => Object.keys(status.projects ?? {}), [status.projects])
  const views = useWindowViews(sessions, loaded)
  const mirrored = useMirrored(views)
  const links = views?.links
  const mirrors = useMemo(() => views?.tabs(sessions, links) ?? [], [views, sessions, links])
  const workspaces = useMemo(() => deriveWorkspaces(mirrors.length ? [...sessions, ...mirrors] : sessions, projects, groups),
    [sessions, mirrors, projects, groups])
  const act = useAquaActions()
  const termAct = useTerminalActions()
  const marks = useMsgMarkActions()
  const [native] = useState(isNative)
  const vp = useViewport()
  // The colour scheme (Settings › Terminal › Colour scheme) on the window's tokens.
  const scheme = useWindowScheme()
  const pendingTerminal = useTerminalLimit()
  const [fullscreen, setFullscreen] = useState(false)
  useEffect(() => observeFullscreen(setFullscreen), [])
  const fullscreenLabel = fullscreen ? t('Exit fullscreen') : t('Enter fullscreen')
  const layout = useWindowPreferences()
  // The tab strip: titles the programs set, the chats' facts, Alt held.
  const tabInfo = useTabInfo()
  const { data: pingStatuses } = usePingStatuses()
  const pingAgents = useMemo(() => enrolledTabs(sessions, tabInfo, pingStatuses), [sessions, tabInfo, pingStatuses])
  const oscTitles = useOscTitles()
  const named = useNamed()
  const alt = useAltHeld()
  const nowMs = useMinuteClock()
  const titleOf = useCallback((s: AquaSession) => tabTitle(s, tabInfo?.[s.id], oscTitles, named), [tabInfo, oscTitles, named])
  const [plusOpen, setPlusOpen] = useState(false)
  // Page tabs: «New chat» and «Agents» open as tabs of this
  // window, after the terminals. One of each; a page in front covers the
  // terminal, and nothing gives the hidden terminal the keyboard meanwhile.
  const [pages, setPages] = useState<PageKind[]>([])
  const [pageOn, setPageOn] = useState<PageKind | null>(null)
  const pageOnRef = useRef<PageKind | null>(null)
  pageOnRef.current = pageOn
  useEffect(() => {
    const again = () => void refreshStripFromServer((u) => getJson(u))
    window.addEventListener('focus', again)
    return () => window.removeEventListener('focus', again)
  }, [])

  const fixedChat = view.detached
  const fixedWs = view.ws ? resolveWs(view.ws, workspaces) : ''
  const kind: 'main' | 'ws' | 'chat' = fixedChat ? 'chat' : fixedWs ? 'ws' : 'main'
  const hasDashboard = native && hasNativeDashboard() && !view.detached && !view.ws
  const hasHandovers = !view.detached && !view.ws
  const dashboard = useDashboard(hasDashboard, hasHandovers)

  /* ------------------------------------------------ which terminal is in front */
  const [picked, setPicked] = useState(() => fixedChat || (kind === 'main' ? readPref(ACTIVE_KEY) || '' : ''))
  const [lastTabs, setLastTabs] = useWindowPref(WS_TABS_KEY, parseLastTabs, JSON.stringify)
  const [tabOrder, setTabOrder] = useWindowPref(TAB_ORDER_KEY, parseTabOrder, JSON.stringify)
  const [split, setSplit] = useState<{ workspace: string; id: string }>()
  const [tabSelection, setTabSelection] = useState<{ ws: string; anchor: string; ids: string[] }>()
  const [collapsedGroups, setCollapsedGroups] = useWindowPref(COLLAPSED_GROUPS_KEY, parseCollapsedGroups, JSON.stringify)
  const collapseGroup = useCallback((id: string, collapsed: boolean) => {
    setCollapsedGroups(saved => collapsed ? [...new Set([...saved, id])] : saved.filter(key => key !== id))
  }, [setCollapsedGroups])
  const [wsSel, setWsSel] = useState(() => kind === 'main' ? readPref(WORKSPACE_KEY) || '' : '')
  const byId = useMemo(() => new Map(sessions.map((s) => [s.id, s])), [sessions])
  const pickedS = views?.inWorkspace(wsSel, byId.get(picked)) ?? byId.get(picked)
  // At first: the workspace of a chat waiting on you, else of the newest terminal.
  const firstWs = useMemo(() => {
    const all = workspaces.flatMap((w) => w.sessions.map((s) => ({ w, s })))
    const pick = all.find((x) => waitsForYou(x.s)) ?? all.sort((a, b) => (b.s.created || '').localeCompare(a.s.created || ''))[0]
    return pick?.w.id ?? workspaces[0]?.id ?? ''
  }, [workspaces])
  // A stored workspace can precede the session/group lists, or have been removed.
  const ready = loaded && !groupsQ.isPending
  const selectedWs = !ready || workspaces.some((w) => w.id === wsSel) ? wsSel : ''
  const ws = fixedWs || selectedWs || (pickedS ? wsIdOf(pickedS, groups) : '') || firstWs
  const wsObj = workspaces.find((w) => w.id === ws)
  const teamStrip = useTeamStrip(kind !== 'chat' && wsObj?.kind === 'project' ? wsObj.key : '', !!pageOn?.startsWith('team:'))
  const { grouped } = teamStrip
  const graph = teamStrip.teams.find(team => pageOn === `team:${team.id}`)
  useEffect(() => {
    if (pageOn?.startsWith('team:') && !graph) setPageOn(null)
  }, [graph, pageOn])
  const active: AquaSession | undefined = kind === 'chat'
    ? byId.get(fixedChat)
    : pickedS && wsIdOf(pickedS, groups) === ws ? pickedS : lastTabIn(wsObj, lastTabs)

  // Whatever brought a tab to the front, its workspace opens on it next time.
  const activeId = active?.id ?? ''
  const drafts = useSavedDrafts(!!activeId)
  const splitId = split?.workspace === ws && split.id !== activeId ? split.id : ''
  const activeWs = active ? wsIdOf(active, groups) : ''
  useEffect(() => {
    if (!ready || kind === 'chat' || !activeId || !activeWs) return
    setLastTabs((local) => rememberTab(local, activeWs, activeId))
  }, [ready, kind, activeId, activeWs, setLastTabs])
  // The tabs last in front, newest first: their terminals stay mounted (KEEP_SCREENS).
  const [recent, setRecent] = useState<string[]>([])
  // Record the active tab before the strip can receive another click.
  useLayoutEffect(() => {
    if (!activeId) return
    setRecent((r) => r[0] === activeId ? r : [activeId, ...r.filter((x) => x !== activeId)].slice(0, KEEP_SCREENS))
  }, [activeId])
  const [level, setLevel] = useState<Level>('chat')
  const [settled, setSettled] = useState(true)
  useEffect(() => {
    if (level !== 'chat') { setSettled(false); return }
    const h = setTimeout(() => setSettled(true), CHAT_LAYOUT_SETTLE_MS)
    return () => clearTimeout(h)
  }, [level])
  const [folded, setFolded] = useState(false)
  const unfoldedAt = useRef(0)
  const [instant, setInstant] = useWindowPref(MOTION_KEY, parseMotion, encodeMotion)
  const [accessRef, setAccessRef] = useState('')
  const access = teamStrip.view?.agents.find(a => a.sessionRef === accessRef && accessRef)
  const [menu, setMenu] = useState<Menu>(null)
  const [rtab, setRtab] = useState<RightTab>('messages')
  /** An ended terminal the operator chose to open a plain shell in. */
  const [reopened, setReopened] = useState('')
  const [flashText, setFlash] = useState<{ text: string; n: number } | null>(null)
  const flash = useCallback((text: string) => setFlash((f) => ({ text, n: (f?.n ?? 0) + 1 })), [])
  useEffect(() => {
    if (!flashText) return
    const h = setTimeout(() => setFlash(null), NOTICE_DURATION_MS)
    return () => clearTimeout(h)
  }, [flashText])

  /** The keyboard back to the terminal, after any action of the chrome. */
  const refocus = useCallback(() => {
    setTimeout(() => {
      if (pageOnRef.current) return
      // A double click on a tab opens its name editor after selecting the tab.
      if (document.activeElement?.matches('[data-tab] input')) return
      document.querySelector<HTMLTextAreaElement>('.aqua-screen .xterm-helper-textarea')?.focus()
    }, 0)
  }, [])
  useEffect(() => {
    if (!restoreFocus) return
    restoreFocus.current = refocus
    return () => { restoreFocus.current = null }
  }, [restoreFocus, refocus])
  const dashboardShown = dashboard.shown
  const handoversShown = dashboard.handovers
  // A detail panel over the terminal (detail/): modal while open; the window re-renders on its open and close only.
  const detailShown = useDetail() !== null
  const [handoversOpened, setHandoversOpened] = useState(handoversShown)
  const terminalShown = !dashboardShown && !handoversShown
  const terminalInput = useRef<HTMLTextAreaElement | null>(null)
  const returnToTerminal = () => {
    dashboard.show(false)
    const input = terminalInput.current
    if (input?.isConnected && input.closest('.aqua-screen, .aqua-right-pane')) {
      requestAnimationFrame(() => input.focus({ preventScroll: true }))
    } else refocus()
  }
  const focusRight = useCallback(() => {
    setTimeout(() => !pageOnRef.current && document.querySelector<HTMLTextAreaElement>('.aqua-right-pane .xterm-helper-textarea')?.focus(), 0)
  }, [])
  const showRight = (id: string) => {
    setMenu(null)
    setSplit({ workspace: ws, id })
    setLevel('chat')
    focusRight()
  }

  const select = useCallback((workspace: string, id: string) => {
    setTabSelection(undefined)
    setWsSel(workspace)
    setPicked(id)
    if (kind === 'main') {
      persistPref(WORKSPACE_KEY, workspace)
      persistPref(ACTIVE_KEY, id)
    }
  }, [kind])

  const visit = useCallback((workspace: string, id: string) => {
    pageOnRef.current = null
    setPageOn(null)
    select(workspace, id)
    setLevel('chat')
    setMenu(null)
    refocus()
  }, [select, refocus])

  // `fresh`: a terminal just opened, which the list read before it does not have yet.
  const go = useCallback((id: string, fresh?: AquaSession) => {
    const s = views?.inWorkspace(ws, byId.get(id)) ?? byId.get(id) ?? fresh
    if (!s) return
    if (kind === 'chat' && id !== fixedChat) return
    if (kind === 'ws' && wsIdOf(s, groups) !== fixedWs) { openWindow(detachUrl('chat', id)); return }
    if (!grouped && s.group && collapsedGroups.includes(s.group)) collapseGroup(s.group, false)
    visit(wsIdOf(s, groups), id)
  }, [views, ws, byId, kind, fixedChat, fixedWs, groups, grouped, collapsedGroups, collapseGroup, visit])

  const goWs = useCallback((id: string, to: Level = 'chat') => {
    if (fixedWs || kind === 'chat') return
    const w = workspaces.find((x) => x.id === id)
    const first = lastTabIn(w, lastTabs)
    pageOnRef.current = null
    setPageOn(null)
    select(id, first?.id ?? '')
    setMenu(null)
    setLevel(to)
    if (to === 'chat') refocus()
  }, [fixedWs, kind, workspaces, select, refocus, lastTabs])

  const out = () => { if (kind !== 'chat') { setLevel((l) => stepOut(l, kind === 'ws')); (document.activeElement as HTMLElement | null)?.blur?.() } }
  const into = () => setLevel((l) => { const n = stepIn(l); if (n === 'chat') refocus(); return n })
  const cycle = () => { if (kind === 'chat') return; const n = cycleLevel(level, kind === 'ws'); setLevel(n); if (n === 'chat') refocus(); else (document.activeElement as HTMLElement | null)?.blur?.() }

  /* -------------------------------------------------------------- geometry */
  const [open, setOpen] = useState({ left: false, right: false })
  const [settingsFromLeft, setSettingsFromLeft] = useState<boolean | null>(null)
  const settingsOpen = settingsFromLeft !== null
  const [seats, setSeats] = useState<Seats>({ left: null, right: null })
  const [slide, setSlide] = useState(0)
  const [sidebarMode, setSidebarMode] = useWindowPref(SIDEBAR_MODE_KEY, parseSidebarMode, String)
  const sides = kind === 'chat' ? { left: false, right: false } : open
  const at: Seats = native ? { left: sides.left ? 'left' : null, right: sides.right ? 'right' : null } : { left: sides.left ? seats.left : null, right: sides.right ? seats.right : null }
  const wanted = widths(at)
  const [pendingNativeW, setPendingNativeW] = useState<number | null>(null)
  const growWait = useRef<ReturnType<typeof setTimeout>>()
  useEffect(() => {
    // A resize from an earlier toggle can arrive after the next one starts.
    // Only the current destination confirms the pending request.
    const actualWidth = window.innerWidth
    setPendingNativeW((pending) => pending === vp.w && pending === actualWidth ? null : pending)
  }, [vp.w])
  useEffect(() => () => clearTimeout(growWait.current), [])
  const nativeFrameW = sidebarMode === 'inward' ? vp.w : pendingNativeW ?? vp.w
  const { lw, rw } = native ? fitSidebarWidths(nativeFrameW, wanted.lw, wanted.rw) : wanted
  const termW = native ? nativeFrameW - lw - rw : Math.max(360, Math.min(1000, vp.w - 2 * MARGIN))
  // Inward panels resize the terminal inside a stationary window. Its title
  // controls stay attached to the window edges while its body gets narrower.
  // The frame follows the CSS viewport before React receives a native resize.
  const fixedSidebarControls = native && sidebarMode === 'inward'
  const headerLeft = fixedSidebarControls ? 0 : lw
  const headerRight = fixedSidebarControls ? 0 : rw
  const headerWidth = fixedSidebarControls ? nativeFrameW : termW
  const termX = native ? lw : Math.round((vp.w - termW) / 2) + slide
  const frameH = native ? vp.h : vp.h - 2 * MARGIN
  const bar = folded ? BAR_FOLDED : Math.round(BAR / layout.prefs.titleScale)
  const bandRef = useRef<HTMLDivElement>(null)
  const [measuredBandH, setMeasuredBandH] = useState(0)
  useLayoutEffect(() => {
    const el = bandRef.current
    if (!networkDownSince || !el) {
      setMeasuredBandH(0)
      return
    }
    const read = () => {
      const h = Math.ceil(el.getBoundingClientRect().height)
      setMeasuredBandH(h > 0 ? h : OFFLINE_BAND_HEIGHT)
    }
    read()
    if (typeof ResizeObserver !== 'function') return
    const ro = new ResizeObserver(read)
    ro.observe(el)
    return () => ro.disconnect()
  }, [networkDownSince])
  const bandH = networkDownSince ? (measuredBandH || OFFLINE_BAND_HEIGHT) : 0
  const contentTop = Math.round(bar + bandH)
  useLayoutEffect(() => {
    if (hasDashboard) setDashboardView(dashboardShown, contentTop)
  }, [hasDashboard, dashboardShown, contentTop])
  // The native dashboard view lies over the whole window under the title row (and offline band): a panel opened from the row shows the terminal side first.
  const showDashboard = dashboard.show
  useLayoutEffect(() => {
    if (detailShown && dashboardShown) showDashboard(false)
  }, [detailShown, dashboardShown, showDashboard])
  const strip = kind === 'chat' ? 0 : Math.round(STRIP / layout.prefs.tabsScale)
  const bodyH = Math.max(120, frameH - contentTop - strip - (native ? 0 : 2))

  function growWindow(left: number, right: number) {
    if (!left && !right) return
    // Use the destination width as soon as the panels change. During a
    // shrink, drawing at the old native width briefly expands the live PTY.
    // If the compositor declines the change, the timeout uses the real width.
    setPendingNativeW((prev) => Math.max(termW, (prev ?? window.innerWidth) + left + right))
    post({ op: 'grow', left, right })
    clearTimeout(growWait.current)
    growWait.current = setTimeout(() => setPendingNativeW(null), WINDOW_RESIZE_ACK_TIMEOUT_MS)
  }

  const previousMode = useRef(sidebarMode)
  useLayoutEffect(() => {
    if (previousMode.current === sidebarMode) return
    previousMode.current = sidebarMode
    const sign = sidebarMode === 'outward' ? 1 : -1
    if (native) growWindow(sign * wanted.lw, sign * wanted.rw)
  })

  function toggle(side: Side, on = !sides[side], focus = true) {
    if (kind === 'chat') return
    const other: Side = side === 'left' ? 'right' : 'left'
    const width = side === 'left' ? LW : RW
    if (native) {
      setOpen((o) => ({ ...o, [side]: on }))
      if (sidebarMode === 'outward') growWindow(side === 'left' ? (on ? width : -width) : 0, side === 'right' ? (on ? width : -width) : 0)
      if (focus) refocus()
      return
    }
    if (!on) {
      setOpen((o) => ({ ...o, [side]: false }))
      setSeats((s) => ({ ...s, [side]: null }))
      if (slide && !sides[other]) setSlide(0)
      refocus()
      return
    }
    const x = termX
    const p = placeSide(x, termW, vp.w, at, side)
    if (p.slide && sides[other]) {
      const seat = seatBoth(x, termW, vp.w)
      if (seat) { setSeats(seat); setOpen({ left: true, right: true }); flash(t('Both sidebars seated where the screen has room; the terminal and the toggles stay')); refocus(); return }
    }
    if (p.pick !== side) flash(side === 'left' ? t('No room on the left: the sidebar opens on the right; the terminal and the toggles stay') : t('No room on the right: the sidebar opens on the left; the terminal and the toggles stay'))
    if (p.slide) { setSlide((v) => v + p.slide); flash(t('No room on either side: the window moved in')) }
    setSeats((s) => ({ ...s, [side]: p.pick }))
    setOpen((o) => ({ ...o, [side]: true }))
    if (focus) refocus()
  }

  function toggleSettings() {
    if (settingsOpen) {
      setSettingsFromLeft(null)
      if (!settingsFromLeft) toggle('left', false)
      refocus()
    } else {
      setSettingsFromLeft(sides.left)
      if (!sides.left) toggle('left', true, false)
    }
  }

  /* ------------------------------------------------------------- the title */
  const activeTitle = active ? titleOf(active) : ''
  const title = active ? (kind === 'chat' ? `${activeTitle} — ${t('from')} ${wsObj?.name ?? active.project}` : `${activeTitle} — ${wsObj?.name ?? ''}`) : 'SP Aqua'
  useEffect(() => {
    document.title = title
    post({ op: 'title', text: title })
  }, [title])

  /* ---------------------------------------------------- the smart timer */
  // The tab in front is the work at hand: while this window is in front and
  // you give input, the timer hears of its project and task (the beats the
  // app's pages send, source "window"; timeauto.py counts them).
  const workProject = active?.project ?? ''
  const workTask = active?.task_id ?? ''
  useWorkBeats(() => (workProject && terminalShown ? { project: workProject, taskId: workTask } : null), 'window',
    !terminalShown ? '' : `${workProject}\n${workTask}`)

  /* ------------------------------------------------- health and time */
  // Variant a «quiet»: the main window only, so two windows never count the same work twice.
  const health = kind === 'main'
  useHealthRuntime(health ? workProject : '')
  const healthEdge = useHealthEdge()

  /* ------------------------------------------------------------- typing */
  const typing = useMemo(() => new TypingBatcher(sendTyping), [])
  useEffect(() => {
    const away = () => void typing.flush()
    window.addEventListener('pagehide', away)
    return () => { window.removeEventListener('pagehide', away); void typing.flush() }
  }, [typing])

  /* ------------------------------------------------------------- restore */
  const { data: services } = useServices(kind === 'main')
  const [restoreOut, setRestoreOut] = useState<RestoreResult[] | null>(null)
  const [restoring, setRestoring] = useState(false)
  const restoreQ = useRestoreNeeded(restoring, teamStrip.mirrors)
  const [restoreFailed, setRestoreFailed] = useState(false)
  const [restoreShut, setRestoreShut] = useState(false)
  const [resumeResults, setResumeResults] = useState<Record<string, { pending: boolean; text: string }>>({})
  const owner = active?.remembered_agent
  const resumeKey = `${activeId}/${owner}`
  const resumeResult = resumeResults[resumeKey]
  const stopped = active && ['shell', 'ended', 'asleep'].includes(active.state)
  const resumeDisabled = active?.backend !== 'tmux' || !status.tmux ? t('Verified resume requires tmux.') : ''
  const resumeTab = async () => {
    if (!active || !owner || !stopped || resumeDisabled || resumeResult?.pending) return
    const show = (pending: boolean, text: string) => setResumeResults(old => ({ ...old, [resumeKey]: { pending, text } }))
    show(true, t('Resuming…'))
    try {
      const result = await act.resumeAgent(active.id, owner)
      show(false, result.reason || (result.status === 'restored' ? t('Agent resumed.') : t('Waiting for input')))
    } catch (error) {
      show(false, error instanceof Error ? error.message : String(error))
    }
  }
  const restoreRows = restoreQ.data?.sessions ?? []
  const restoreProgress = restoreQ.data?.progress
  const showRestore = kind === 'main' && !restoreShut && (restoreRows.length > 0 || restoreOut !== null || restoreFailed || !!restoreProgress)
  const runRestore = async (activeOnly = false) => {
    setRestoring(true)
    setRestoreFailed(false)
    try {
      const results = await act.restore(activeOnly)
      if (!results) {
        setRestoreFailed(true)
      } else if (results.length) {
        setRestoreOut((previous) => {
          const current = new Map((previous ?? []).map((result) => [result.id, result]))
          for (const result of results) current.set(result.id, result)
          return [...current.values()]
        })
      }
    } finally {
      setRestoring(false)
    }
  }

  /* --------------------------------------------------------- the actions */
  const projectHere = wsObj?.kind === 'project' ? wsObj.key : active?.project || wsObj?.sessions[0]?.project || projects[0] || ''
  const groupHere = wsObj?.kind === 'group' ? wsObj.key : ''
  /** A plain terminal or a server, here or in `project` (an idle project's tile on the top level). */
  const newTerminal = async (role: 'server' | 'shell', project?: string) => {
    setMenu(null)
    const where = project ?? projectHere
    const s = await act.open({ kind: 'shell', project: where, label: role === 'server' ? t('server') : where || t('shell'), role, group: project === undefined ? groupHere : '' })
    if (s) go(s.id, s)
  }
  const newTerminalOnRight = async (s: AquaSession) => {
    setMenu(null)
    const opened = await act.open({ kind: 'shell', project: s.project, cwd: s.cwd || undefined, label: s.project || t('shell'), role: 'shell', group: s.group })
    if (!opened) return
    setTabOrder(saved => {
      const order = orderedTabs(strip_.tabs, saved[ws]).map(({ id }) => id)
      order.splice(order.indexOf(s.id) + 1, 0, opened.id)
      return { ...saved, [ws]: order }
    })
    go(opened.id, opened)
  }
  /** The agent the chat in front runs: the list offers it while the installed ones are read. */
  const currentAgent: AgentCmd = agentOf(active ? tabInfo?.[active.id]?.chat?.tool : undefined, active?.program, active?.command, status.agent)
  const installed = useInstalledAgents()
  const openAgent = async (a: AgentCmd) => {
    setMenu(null)
    const s = await act.open({ kind: 'shell', project: projectHere, label: a, command: a, role: 'chat', group: groupHere })
    if (s) go(s.id, s)
  }
  const activeAgentId = active ? (tabInfo?.[active.id]?.agent_id || active.agent_id || '') : ''
  const activeTool = active ? tabInfo?.[active.id]?.chat?.tool ?? '' : ''
  const branchActive = active && activeAgentId && (activeTool === 'claude-code' || activeTool === 'codex') ? async () => {
    const d = await getJson<{ command: string; project: string; name: string }>(`/api/terminal/branch/${encodeURIComponent(activeAgentId)}`)
      .catch((e: unknown) => { flash(e instanceof Error ? e.message : String(e)); return null })
    if (!d) return
    const s = await act.open({ kind: 'shell', project: d.project || projectHere, label: `${activeTitle} ⑂`, command: d.command, role: 'chat', group: groupHere })
    if (s) { flash(`${t('Branched')}: ${activeTitle}`); go(s.id, s) }
  } : undefined
  const fromTask = async (taskId: string) => {
    const s = await act.open({ kind: 'start', task_id: taskId, project: projectHere, role: 'chat', group: groupHere })
    if (s) go(s.id, s)
  }
  const sleepOne = async (s: AquaSession, asleep: boolean) => { await (asleep ? act.sleep(s.id) : act.wake(s.id)); refocus() }
  const changingWorkspaces = useRef(new Set<string>())
  const sleepWs = async (w: Workspace, asleep: boolean) => {
    if (changingWorkspaces.current.has(w.id)) return
    changingWorkspaces.current.add(w.id)
    try {
      const shown = new Set(w.sessions.map((s) => s.id))
      const current = await readActionSessions()
      const targets = current.filter((s) => shown.has(s.id) && wsIdOf(s, groups) === w.id
        && roleOf(s) !== 'server' && s.state !== 'ended' && isAsleep(s) !== asleep)
      const failed: string[] = []
      for (const s of targets) {
        let reason = ''
        if (asleep) {
          const error = await act.sleep(s.id, true)
          if (error === null) continue
          reason = error
        } else if (await act.wake(s.id, undefined, (message) => { reason = message })) {
          continue
        }
        failed.push(reason ? `${titleOf(s)} (${reason})` : titleOf(s))
      }
      const count = targets.length - failed.length
      const result = asleep ? tn(count, '{n} chat put to sleep; servers keep running', '{n} chats put to sleep; servers keep running')
        : tn(count, '{n} chat woken', '{n} chats woken')
      flash(failed.length ? t('{result}. Failed ({n}): {names}', { result, n: failed.length, names: failed.join(', ') }) : result)
    } catch (error) {
      flash(error instanceof Error ? error.message : String(error))
    } finally {
      changingWorkspaces.current.delete(w.id)
    }
  }
  const detachChat = (id: string) => { setMenu(null); openWindow(detachUrl('chat', id)) }
  const detachWs = (id: string) => { setMenu(null); openWindow(detachUrl('ws', id)) }
  const resume = async (agentId: string) => {
    const s = await act.open({ kind: 'resume', agent: agentId, role: 'chat' })
    if (s) go(s.id, s)
  }
  const openPage = (k: PageKind) => {
    setMenu(null)
    setLevel('chat')
    setPages((p) => p.includes(k) ? p : [...p, k])
    setPageOn(k)
  }
  const closePage = (k: PageKind) => {
    setPages((p) => p.filter((x) => x !== k))
    if (pageOnRef.current === k) { pageOnRef.current = null; setPageOn(null) }
    refocus()
  }
  /**
   * The tab a chat runs in now, for the Agents page only: a running tab
   * first, else a sleeping one. A tab back at its shell (the agent exited,
   * or a restore fell back to the shell: `state: 'shell'`, not asleep) does
   * not hold the chat any more; the page offers Resume for it.
   * (`agentTerminals` keeps those tabs for the dashboard's own path.)
   */
  const liveOf = useCallback((agentId: string): Live | null => {
    const held = agentTerminals(agentId, sessions, tabInfo ?? null).filter((s) => isAsleep(s) || s.state !== 'shell')
    const s = held.find((x) => !isAsleep(x)) ?? held[0]
    return s ? liveFromSession(s, titleOf(s)) : null
  }, [sessions, tabInfo, titleOf])
  /**
   * Resume several chats from the Agents tab, held here so a batch outlives
   * the tab: each through the single Resume's request, after a fresh look at
   * the live tabs (a chat a tab holds now is skipped), checked until its agent runs.
   */
  const resumeMany = useResumeMany({
    preview: readAgentResume,
    deps: {
      open: guarded(async (l) => {
        const s = await act.open({ kind: 'resume', agent: l.agent, role: 'chat', expected_cwd: l.preview.cwd, resume_revision: l.preview.resume_revision })
        return s ? { sid: s.id } : { error: t('the terminal did not open') }
      }, async (agent) => {
        const held = (await readAgentTerminals(agent)).find((s) => isAsleep(s) || s.state !== 'shell')
        return held ? titleOf(held) : null
      }),
      sessions: readActionSessions,
      sleep: (ms) => new Promise((done) => setTimeout(done, ms)),
      now: () => Date.now(),
    },
  })
  /** «Close unneeded», held here so a run outlives its tab: the window's close and sleep paths, quiet (the page shows each error on its row). */
  const closeMany = useCloseMany({
    close: (id, expected) => act.close(id, true, expected),
    sleep: (id) => act.sleep(id, true),
    sessions: readActionSessions,
    wait: (ms) => new Promise((done) => setTimeout(done, ms)),
    now: () => Date.now(),
  })
  const closeWorld = {
    many: closeMany, sessions: readActionSessions,
    inputLine: (id: string) => getJson<InputLine>(`/api/terminal/sessions/${encodeURIComponent(id)}/input-line`),
    restoring: new Set((restoreQ.data?.needed ?? 0) > 0 ? (restoreQ.data?.sessions ?? []).map((r) => r.id) : []),
  }
  const [agentConfirm, setAgentConfirm] = useState<({
    seq: number; agent: string; cwd: string
  } & ({ tab: AquaSession } | { tab: null; preview: AgentResumePreview })) | null>(null)
  const agentRequest = useRef(0)
  const openAgentTerminal = useRef<(target: AgentTerminalTarget) => void>(() => {})
  openAgentTerminal.current = ({ agent, tab }) => {
    const seq = ++agentRequest.current
    setAgentConfirm(null)
    dashboard.show(false)
    void (async () => {
      const choices = await readAgentTerminals(agent)
      if (seq !== agentRequest.current) return
      const target = tab ? choices.find((s) => s.id === tab) : choices[0]
      if (target) {
        if (!isAsleep(target)) go(target.id, target)
        else if (target.wake_cwd_has_controls) flash(t('The terminal folder contains a control character or line break.'))
        else if (target.wake_revision && target.wake_cwd) setAgentConfirm({ seq, agent, tab: target, cwd: target.wake_cwd })
        else flash(t('This agent’s terminal is no longer available'))
        return
      }
      if (tab) { flash(t('This agent’s terminal is no longer available')); return }
      const preview = await readAgentResume(agent)
      if (seq === agentRequest.current) setAgentConfirm({ seq, agent, tab: null, cwd: preview.cwd, preview })
    })().catch((error: unknown) => {
      if (seq === agentRequest.current) flash(String(error instanceof Error ? error.message : error))
    })
  }
  useEffect(() => {
    if (kind === 'main') return observeAgentTerminal((target) => openAgentTerminal.current(target))
  }, [kind])
  /** A chat picked in a detail panel: its terminal tab, when it has one, comes to the front (the panel closes); else nothing. */
  const openChatRef = useRef<(agent: string) => void>(() => {})
  const chatTabRef = useRef<(agent: string) => AquaSession | undefined>(() => undefined)
  chatTabRef.current = (agent) => agentTerminals(agent, sessions, tabInfo ?? null)[0]
  openChatRef.current = (agent) => {
    const tab = chatTabRef.current(agent)
    if (!tab) return
    closeDetail('yield')
    openAgentTerminal.current({ agent, tab: tab.id })
  }
  const openChat = useCallback((agent: string) => openChatRef.current(agent), [])
  const hasChat = useCallback((agent: string) => !!chatTabRef.current(agent), [])
  const goRef = useRef(go)
  goRef.current = go
  /** A tab picked in a detail panel: to the front, the panel closed. */
  const openTab = useCallback((id: string) => { closeDetail('yield'); goRef.current(id) }, [])
  /** The Agents page's Resume: always a new terminal, through the confirm; never a jump to a tab back at its shell. */
  const resumeFromPage = (agent: string) => {
    const seq = ++agentRequest.current
    setAgentConfirm(null)
    readAgentResume(agent).then((preview) => {
      if (seq === agentRequest.current) setAgentConfirm({ seq, agent, tab: null, cwd: preview.cwd, preview })
    }).catch((error: unknown) => {
      if (seq === agentRequest.current) flash(String(error instanceof Error ? error.message : error))
    })
  }

  const cancelAgentTerminal = () => {
    setAgentConfirm(null)
    refocus()
  }
  const confirmAgentTerminal = async () => {
    if (!agentConfirm || agentConfirm.seq !== agentRequest.current) return
    const { agent, tab, cwd } = agentConfirm
    const seq = ++agentRequest.current
    setAgentConfirm(null)
    if (tab) {
      if (!tab.wake_revision) return
      const woke = await act.wake(tab.id, { expected_agent: agent, wake_revision: tab.wake_revision, expected_cwd: cwd })
      if (woke && seq === agentRequest.current) {
        go(tab.id, woke)
        if (woke.observed_cwd) flash(t('Shell folder: {path}', { path: woke.observed_cwd }))
      }
    } else {
      const opened = await act.open({
        kind: 'resume', agent, role: 'chat', expected_cwd: cwd, resume_revision: agentConfirm.preview.resume_revision,
      })
      if (opened && seq === agentRequest.current) go(opened.id, opened)
    }
  }

  const fork = async (m: MsgMark) => {
    const s = await act.open({ kind: 'shell', project: m.project, label: t('fork of {name}', { name: active?.label ?? m.agent_id }), command: m.command, role: 'chat', group: groupHere })
    if (s) { marks.setState(m.target, 'started'); go(s.id, s) }
  }

  /* -------------------------------------------------------------- keys */
  const hidden = useCallback((_sid: string) => false, [])
  const keys: Record<string, (e: KeyboardEvent) => boolean | void> = {
    'mod+shift+ArrowUp': () => out(),
    'mod+shift+ArrowDown': () => into(),
    'alt+BracketLeft': () => settingsOpen ? toggleSettings() : toggle('left'),
    'alt+BracketRight': () => toggle('right'),
    'alt+KeyT': () => { setFolded((f) => !f); refocus() },
    'alt+KeyW': () => { const n = nextWaiting(kind === 'ws' ? workspaces.filter((w) => w.id === fixedWs) : workspaces, active?.id ?? '', hidden); if (n) go(n); else flash(t('No chat is waiting on you')) },
    'alt+KeyN': () => { if (kind !== 'chat') { setMenu(null); setPlusOpen((o) => !o) } },
    'mod+shift+KeyT': () => { if (kind === 'chat') return false; void newTerminal('shell') },
    'alt+Slash': () => setMenu({ kind: 'keys' }),
    'alt+shift+Slash': () => setMenu({ kind: 'keys' }),
    Escape: () => {
      // A card of the title row is open: Escape is its (titleCard catches it before the terminal).
      if (titleCardOpen()) return false
      if (menu) {
        if (menu.kind === 'tabSelection') setTabSelection(undefined)
        setMenu(null)
        refocus()
        return
      }
      if (settingsOpen) { toggleSettings(); return }
      // A page tab in front: Esc closes it, back to the terminal tab behind it.
      // (Not while a dialog or a team's inspector is open over it: Esc closes that first.)
      if (pageOn && level === 'chat' && !plusOpen && !document.querySelector('[aria-modal="true"],[data-team-inspector]')) { closePage(pageOn); return }
      const focused = document.activeElement
      if (markedTabs.length && focused?.matches('[role="tab"]') && tabListRef.current?.contains(focused)) {
        setTabSelection(undefined)
        return
      }
      if (level !== 'chat') { into(); return }
      return false
    },
  }
  const strip_ = foldTabs(workspaces, ws, hidden)
  const projectGroups = wsObj?.kind === 'project' ? (groups ?? []).filter((g) => g.project === wsObj.key) : []
  const sections = teamStrip.sections(tabSections(orderedTabs(strip_.tabs, tabOrder[ws]), projectGroups), strip_.tabs, sessions)
  const collapsedOf = (id: string) => grouped ? teamStrip.collapsed(id) : collapsedGroups.includes(id)
  const activeKey = teamStrip.active(activeId, sections)
  const graphTab = (team: typeof teamStrip.teams[number]) => (
    <GraphTab key={team.id} team={team} selected={graph === team}
      open={() => { setLevel('chat'); setPageOn(`team:${team.id}`); setMenu(null) }} />
  )
  const visibleTabs = sections.flatMap(({ group, tabs }) => group && collapsedOf(group.id) ? [] : tabs)
  const tabPositions = new Map(visibleTabs.map((s, i) => [keyOf(s), i]))
  const selection = !grouped && tabSelection?.ws === ws ? tabSelection : undefined
  const markedTabs = visibleTabs.filter((s: WindowTab) => !s.mirror && selection?.ids.includes(s.id))
  const markRange = (start: string, end: string) => {
    const anchor = [selection?.anchor, start, end].find((id) => id && tabPositions.has(id))!
    const first = tabPositions.get(anchor)!
    const last = tabPositions.get(end)!
    const ids = visibleTabs.slice(Math.min(first, last), Math.max(first, last) + 1).map((tab) => tab.id)
    setTabSelection({ ws, anchor, ids })
  }
  const bulk = !grouped && menu?.kind === 'tabSelection' && wsObj?.kind === 'project' && ws === menu.ws
    ? { project: wsObj.key, tabs: visibleTabs.filter((s) => menu.ids.includes(s.id)), count: menu.ids.length }
    : undefined
  visibleTabs.slice(0, 9).forEach((s, i) => { keys[`alt+Digit${i + 1}`] = () => { teamStrip.pick(s); go(s.id) } })
  const keysRef = useRef(keys)
  keysRef.current = !terminalShown || agentConfirm || detailShown ? {} : keys
  useEffect(() => {
    // Capture: the terminal takes every key it sees, so the window's chords are read before it.
    const onKey = (e: KeyboardEvent) => {
      if (terminalLimitPending()) return
      if (e.target instanceof Element && e.target.closest('[data-inspector-edit]')) return
      const f = keysRef.current[chordOf(e)]
      if (!f || e.isComposing) return
      if (f(e) === false) return
      e.preventDefault()
      e.stopPropagation()
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [])

  // The title row moves the app's window; a double click folds it. Folded,
  // it is a thin row with the title in small type: one click unfolds it, the
  // sidebar toggles sit in the tab strip, and the strip moves the window.
  const onBarDown = (e: React.PointerEvent) => {
    if ((e.target as HTMLElement).closest('button,input,[data-nodrag]') || e.button !== 0) return
    post({ op: 'drag' })
  }

  /* ---------------------------------------------------------- the strip */
  const tabListRef = useRef<HTMLDivElement>(null)
  const tabRefs = useRef(new Map<string, HTMLButtonElement>())
  const groupRefs = useRef(new Map<string, HTMLButtonElement>())
  const activeGroup = sections.find(({ group, tabs }) => group && tabs.some((tab) => keyOf(tab) === activeKey))?.group?.id
  const stripOrder = sections.map(({ group, tabs }) => `${group?.id ?? ''}:${tabs.map((s) => s.id).join(',')}`).join('|')
  useLayoutEffect(() => {
    const strip = tabListRef.current
    if (!strip || !activeId) return
    // Reveal a selected tab without moving focus away from the terminal.
    const reveal = () => {
      const tab = tabRefs.current.get(activeKey) ?? (activeGroup ? groupRefs.current.get(activeGroup) : undefined)
      if (!tab) return
      const visible = strip.getBoundingClientRect()
      const rect = tab.getBoundingClientRect()
      if (rect.width > visible.width || rect.left < visible.left) strip.scrollLeft += rect.left - visible.left
      else if (rect.right > visible.right) strip.scrollLeft += rect.right - visible.right
    }
    reveal()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(reveal)
    observer.observe(strip)
    // Agent/OSC titles can resize earlier tabs after the workspace appears.
    for (const item of strip.children) observer.observe(item)
    return () => observer.disconnect()
  }, [activeId, activeKey, activeGroup, ws, alt, stripOrder, collapsedGroups, visibleTabs.length])
  const menuLeft = (el: HTMLElement) => {
    const frame = el.closest('[data-aqua-frame]')?.getBoundingClientRect()
    return el.getBoundingClientRect().left - (frame?.left ?? 0)
  }
  const plusProps: PlusProps = {
    agent: currentAgent, project: projectHere, path: status.projects?.[projectHere] ?? '', chatTitle: activeTitle,
    act: {
      newChat: () => openPage('new'), shell: () => void newTerminal('shell'), server: () => void newTerminal('server'),
      branch: branchActive ? () => void branchActive() : undefined,
      agents: () => openPage('agents'), task: (id) => void fromTask(id), tidy: () => openPage('close'),
    },
  }
  const waitingHere = wsObj ? wsObj.sessions.filter(waitsForYou).length : 0
  /** A terminal that can show its screen: not asleep, not ended (unless a shell was opened in it). */
  const screenable = (x: AquaSession) => !isAsleep(x) && (x.state !== 'ended' || reopened === x.id || x.restore_screen === true)
  const front = active && screenable(active) ? active : undefined
  const splitSession = views?.inWorkspace(ws, byId.get(splitId)) ?? byId.get(splitId)
  const right = splitSession && screenable(splitSession) && wsIdOf(splitSession, groups) === ws ? splitSession : undefined
  const sourceOf = (s: WindowTab) => views?.source(s, [...sessions, ...mirrors])
  const closeView = (s: WindowTab) => {
    const source = sourceOf(s)
    if (s.mirror) views?.close(s.mirror)
    setMenu(null)
    if (source && s.id === activeId) visit(wsIdOf(source, groups), source.id)
    else {
      if (s.id === activeId) select(ws, lastTabIn(wsObj, lastTabs, id => id === s.id)?.id ?? '')
      refocus()
    }
  }
  const renderTab = (row: WindowTab, under?: string) => {
    const via = views?.inWorkspace(ws, row)
    const s = via ? { ...row, ...via } : row
    const key = keyOf(s)
    const on = key === activeKey && !pageOn
    const i = tabPositions.get(key)!
    const previous = visibleTabs[i - 1]
    const ping = pingStatuses?.[s.agent_id]
    return (
      <StripTab key={key} teamMode={teamStrip.mirrors} s={s} mirrorCount={s.mirror ? views?.count(s.id) ?? null : undefined} title={titleOf(s)} f={factsOf(s, tabInfo?.[s.id], nowMs)} index={i} on={on}
        marked={markedTabs.some((tab) => tab.id === s.id)} dim={on && level !== 'chat'} alt={alt}
        waiting={waitingByAgent.get(s.agent_id)}
        pingWait={ping?.state === 'waiting_draft' && ping.terminal_id === s.id ? pingDraftWait(ping, nowMs) : undefined}
        under={under} gapBefore={roleOf(s) === 'server' && !!previous && roleOf(previous) !== 'server'} canClose
        tabRef={(el) => { if (el) tabRefs.current.set(key, el); else tabRefs.current.delete(key) }}
        onSelect={(e) => {
          if (s.id === right?.id && level === 'chat' && !(e?.shiftKey || e?.metaKey || e?.ctrlKey)) { focusRight(); return }
          if (grouped) { teamStrip.pick(s); go(s.id); return }
          if (s.mirror || !canGroup || wsObj?.kind !== 'project' || !(e?.shiftKey || e?.metaKey || e?.ctrlKey)) { go(s.id); return }
          if (e.shiftKey) {
            markRange(activeId, s.id)
          } else {
            const ids = selection ? markedTabs.map((tab) => tab.id) : tabPositions.has(activeId) ? [activeId] : []
            setTabSelection({ ws, anchor: s.id, ids: ids.includes(s.id) ? ids.filter((id) => id !== s.id) : [...ids, s.id] })
          }
        }}
        onClose={s.mirror ? () => closeView(s) : () => void act.close(s.id).then(refocus)}
        onRename={(v) => { void act.rename(s.id, v).then(refocus) }}
        onDropTab={grouped ? undefined : (source, before) => {
          const order = moveTab(sections, source, s.id, before)
          if (!order) return
          setTabOrder(saved => ({ ...saved, [ws]: order }))
        }}
        onMenu={(el) => {
          const x = menuLeft(el)
          if (markedTabs.length > 1 && markedTabs.some((tab) => tab.id === s.id)) {
            setMenu({ kind: 'tabSelection', ws, ids: markedTabs.map((tab) => tab.id), x })
          } else {
            setTabSelection(undefined)
            setMenu({ kind: 'tab', id: s.id, x })
          }
        }} />
    )
  }
  const stripEl = kind === 'chat' ? null : (
    <div data-window-tabs data-compact={layout.prefs.tabsScale > 1 || undefined} className={`shrink-0 flex items-end gap-2 px-6 min-w-0 relative ${native && folded ? 'aq-app-drag' : ''}`} style={{ height: strip, background: 'var(--r2-strip)', borderBottom: '1px solid var(--aq-line)', paddingLeft: folded ? 24 : undefined, paddingRight: folded ? 24 : undefined, '--aq-tab-height': `${Math.max(14, strip - 6)}px` } as CSSProperties}>
      {teamStrip.enabled && <ViewSwitch grouped={grouped} change={mode => {
        setTabSelection(undefined); setMenu(null); teamStrip.mode(mode)
      }} />}
      <div ref={tabListRef} className="flex items-end gap-1 min-w-0 overflow-x-auto overflow-y-hidden r2-tabs" role="tablist" aria-label={t('Chats')}
        onKeyDown={(e) => {
          if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return
          const list = [...e.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]')]
          const i = list.indexOf(document.activeElement as HTMLElement)
          if (i < 0) return
          const next = i + (e.key === 'ArrowRight' ? 1 : -1)
          if (e.shiftKey && !grouped && canGroup && wsObj?.kind === 'project') {
            const target = Math.max(0, Math.min(next, list.length - 1))
            const start = list[i]?.closest<HTMLElement>('[data-tab]')?.dataset.tab
            const end = list[target]?.closest<HTMLElement>('[data-tab]')?.dataset.tab
            if (start && end) markRange(start, end)
            list[target]?.focus()
          } else {
            list[(next + list.length) % list.length]?.focus()
          }
          e.preventDefault()
        }}>
        {!grouped && teamStrip.teams.map(graphTab)}
        {sections.map(({ group, tabs, team }) => {
          if (!group) return renderTab(tabs[0]!, wsObj?.kind === 'group' ? lane(wsObj.color) : undefined)
          const collapsed = collapsedOf(group.id)
          const color = lane(group.color)
          const waiting = collapsed && tabs.find(waitsForYou)
          return (
            <div key={group.id} role="group" aria-label={group.name} className="flex shrink-0 items-end gap-1 mx-2">
              <div className="flex h-[22px] items-center mb-[2px] overflow-hidden rounded-[5px]" style={{ background: 'var(--aq-hover)', borderBottom: `2px solid ${color}` }}>
                <button type="button" data-nodrag className="aq-btn !h-[20px] !rounded-none focus-visible:!outline-offset-[-2px] gap-4"
                  ref={(el) => { if (el) groupRefs.current.set(group.id, el); else groupRefs.current.delete(group.id) }}
                  aria-label={group.name} aria-expanded={!collapsed} aria-current={collapsed && activeGroup === group.id ? 'true' : undefined}
                  data-on={collapsed && activeGroup === group.id} onClick={() => team ? teamStrip.toggle(group.id) : collapseGroup(group.id, !collapsed)}>
                  {collapsed ? <ChevronRight size={11} /> : <ChevronDown size={11} />}
                  {!team && <span className="max-w-[110px] truncate">{group.name}</span>}
                  {!team && collapsed && <span className="text-10 tabular-nums opacity-75">{tabs.length}</span>}
                  {waiting && <span className="aq-dot waiting" aria-label={t('your turn')} />}
                </button>
                {team ? graphTab(team) : <button type="button" data-nodrag className="aq-btn icon !h-[20px] !rounded-none focus-visible:!outline-offset-[-2px]" aria-haspopup="menu"
                  aria-label={t('Tab group settings: {name}', { name: group.name })}
                  onClick={(e) => setMenu({ kind: 'tabGroup', id: group.id, x: menuLeft(e.currentTarget) })}><Menu size={10} /></button>}
              </div>
              {!collapsed && tabs.map((s) => renderTab(s, color))}
            </div>
          )
        })}
        {!strip_.tabs.length && !teamStrip.teams.length && !pages.length && <span className="self-center px-8 text-12 aq-ink3">{t('No terminal here yet.')}</span>}
        {pages.map((k) => {
          const name = k === 'new' ? t('New chat') : k === 'agents' ? t('Agents') : t('Close unneeded')
          return (
            <div key={k} className="relative shrink-0 flex items-end" data-page-tab={k}>
              <button type="button" role="tab" data-nodrag aria-selected={pageOn === k} className="aq-tab !h-[var(--aq-tab-height,26px)] pr-24"
                onClick={() => { setLevel('chat'); setPageOn(k) }}>
                {k === 'new' ? <Plus size={11} /> : k === 'agents' ? <History size={11} /> : <ListX size={11} />}<span className="truncate">{name}</span>
              </button>
              <button type="button" data-nodrag className="absolute right-[4px] top-1/2 -translate-y-1/2 w-[16px] h-[14px] inline-flex items-center justify-center rounded-[4px] hover:bg-[var(--aq-hover)] aq-ink3"
                aria-label={`${t('Close the tab')} ${name}`} title={`${t('Close the tab')} ${name}`} onClick={() => closePage(k)}><X size={11} /></button>
            </div>
          )
        })}
      </div>
      {kind === 'main' && strip_.folded.length > 0 && (
        <span className="self-center relative ml-4 shrink-0">
          <button type="button" data-nodrag className="aq-btn line !h-[20px] text-11" aria-expanded={menu?.kind === 'others'} aria-haspopup="menu"
            onClick={() => setMenu(menu?.kind === 'others' ? null : { kind: 'others' })} title={t('The other workspaces, folded')}>
            +{strip_.folded.length}
            {strip_.anyWaiting && <span className="w-[6px] h-[6px] rounded-full" style={{ background: 'var(--aq-wait)' }} aria-label={t('your turn')} />}
          </button>
          {menu?.kind === 'others' && (
            <Float label={t('The other workspaces, folded')} className="top-[24px] left-0 w-[280px]">
              {strip_.folded.map(({ ws: w, count, waiting }, i) => (
                <div key={w.id} className="flex items-center">
                  <button type="button" role="menuitem" autoFocus={i === 0} data-nodrag className="aq-row h-[28px] px-8 text-12 flex-1 min-w-0" onClick={() => goWs(w.id)}>
                    <Swatch w={w} />
                    <span className="truncate" style={{ color: 'var(--aq-ink)' }}>{w.name}</span>
                    {w.kind === 'group' && <span className="aq-chip">{t('group')}</span>}
                    <span className="ml-auto font-mono text-10 aq-ink3">{count}</span>
                    {waiting > 0 && <span className="w-[6px] h-[6px] rounded-full shrink-0" style={{ background: 'var(--aq-wait)' }} aria-label={t('your turn')} />}
                  </button>
                  {w.kind === 'group' && <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={`${t('Group')} ${w.name}`} onClick={() => setMenu({ kind: 'group', ws: w.id })}><Menu size={11} /></button>}
                </div>
              ))}
            </Float>
          )}
        </span>
      )}
      <PlusButton {...plusProps} open={plusOpen} setOpen={setPlusOpen} />
    </div>
  )

  /* ----------------------------------------------------------- the body */
  const dur = instant ? 0 : 200
  const cols = termW >= 900 ? 3 : 2
  const tiles = tilesOf(wsObj)
  const tileIndex = Math.max(0, tiles.findIndex((s) => s.id === active?.id))
  const tileW = (termW - 2 * PAD - (cols - 1) * GAP) / cols
  const zoomTo = `translate(${PAD + (tileIndex % cols) * (tileW + GAP)}px, ${CRUMB + PAD + HEAD + GAP + Math.floor(tileIndex / cols) * (TILE_H + GAP)}px) scale(${tileW / termW})`
  const showLevels = level !== 'chat' || !settled
  // The tab in front and the ones last in front, mounted; in a fixed order, so a switch moves no DOM.
  const kept = [activeId, right?.id ?? '', ...recent].filter((id, i, all) => id && all.indexOf(id) === i)
    .map((id) => byId.get(id)).filter((x): x is AquaSession => !!x && screenable(x)).slice(0, KEEP_SCREENS)
    .sort((a, b) => a.id.localeCompare(b.id))
  const visibleOrder = [front?.id, right?.id, (!front && active) ? active.id : ''].filter((id): id is string => !!id)
  const allDrafts = drafts.data?.drafts ?? []
  const forceNotice = drafts.data?.force_delivery_notice
  // Choose one single notice owner across the whole window so split panes never duplicate Got it.
  const noticeOwnerDraftId = (() => {
    if (!forceNotice) return ''
    for (const sid of visibleOrder) {
      const match = allDrafts.find((d) => (d.terminal_id ?? d.id) === sid && d.lossy && d.agent_id === forceNotice.agent_id)
      if (match) return match.id
    }
    return ''
  })()
  const recoveryOf = (x: AquaSession) => {
    const recoverables = allDrafts.filter((d) => (d.terminal_id ?? d.id) === x.id)
    const errTime = x.agent_error ? formatErrorClock(x.agent_error.at) : ''
    const permTime = x.agent_permission ? formatErrorClock(x.agent_permission.at) : ''
    return <>
      {x.restore_status === 'failed' && x.restore_reason && (
        <div role="status" className="shrink-0 bg-surface px-12 py-6 text-12 text-secondary">{x.restore_reason}</div>
      )}
      {x.agent_error && (
        <div role="status" className="flex shrink-0 items-center gap-8 bg-surface px-12 py-6 text-12">
          <span className="font-medium shrink-0" style={{ color: 'var(--aq-down)' }}>
            {t('stopped on error, {time}', { time: errTime })}
          </span>
          <span className="truncate text-secondary" title={x.agent_error.text}>{x.agent_error.text}</span>
        </div>
      )}
      {x.agent_permission && (
        <div role="status" className="flex shrink-0 items-center gap-8 bg-surface px-12 py-6 text-12">
          <span className="font-medium shrink-0" style={{ color: 'var(--aq-wait)' }}>
            {x.agent_permission.kind === 'action'
              ? t('waiting for action in agy, since {time}', { time: permTime })
              : t('waiting for permission, since {time}', { time: permTime })}
          </span>
          <span className="truncate font-mono text-secondary" title={x.agent_permission.text}>{x.agent_permission.text}</span>
        </div>
      )}
      {x.startup_question === 'survey' && (
        <div role="status" className="flex shrink-0 items-center gap-8 bg-surface px-12 py-6 text-12">
          <span className="text-secondary">{t('agy is waiting for a survey answer')}</span>
          <button type="button" className="aq-btn line" onClick={() => void termAct.type(x.id, '0', false).catch(() => flash(t('Could not send key to terminal')))}>
            {t('Close')}
          </button>
        </div>
      )}
      {recoverables.map((recoverable) => (
        <DraftRecovery key={`${recoverable.id} ${recoverable.copy ?? ''}`} draft={recoverable}
          forceNotice={recoverable.id === noticeOwnerDraftId ? forceNotice : undefined} />
      ))}
      {!noticeOwnerDraftId && forceNotice && x.id === activeId && <ForceDeliveryNotice notice={forceNotice} />}
    </>
  }
  // Only the terminal in front wears .aqua-screen (refocus, the tests); the others are hidden whole.
  const screenOf = (x: WindowTab) => {
    const on = x.id === front?.id && x.project === front.project
    const beside = x.id === right?.id && x.project === right.project
    const showing = on || beside
    const agentId = tabInfo?.[x.id]?.agent_id || x.agent_id || ''
    const Pane = agentId && x.project && roleOf(x) === 'chat' && mirrored(x) ? MirrorScreen : Screen
    return (
      <div key={x.mirror?.viewId ?? x.id} className={`absolute inset-0 min-w-0 flex flex-col ${on ? 'aqua-screen' : beside ? 'aqua-right-pane border-l border-border-default' : 'aqua-kept'}`}
        style={beside ? { left: '50%' } : on && right ? { right: '50%' } : showing ? undefined : { display: 'none' }}
        role={beside ? 'region' : undefined} aria-label={beside ? t('Terminal on the right') : undefined} aria-hidden={showing ? undefined : true}>
        {beside && <div className="flex shrink-0 items-center justify-between gap-6 px-6 text-11" style={{ background: 'var(--r2-strip)' }}>
          <span className="truncate">{titleOf(x)}</span>
          <button type="button" className="aq-btn icon" aria-label={t('Close the right pane')} title={t('Close the right pane')}
            onClick={() => { setSplit(undefined); refocus() }}><X size={12} /></button>
        </div>}
        {showing && recoveryOf(x)}
        <div className="relative flex-1 min-h-0">
        {/* A right click on a message opens its menu; ids are links (messageMenu/). */}
        {x.state === 'ended' && x.restore_screen ? <FailedRestoreScreen session={x} visible={showing} /> : (
        <MessageLayer agentId={agentId} project={x.project} say={flash} refocus={beside ? focusRight : refocus} goTo={kind === 'chat' ? undefined : !views ? go : id => {
          const target = views.inWorkspace(ws, byId.get(id)) ?? byId.get(id)
          if (target && (kind !== 'ws' || wsIdOf(target, groups) === fixedWs)) views.remember(x, target)
          go(id)
        }}>
          {(layer) => (
            <Suspense fallback={null}><Pane agentId={agentId} link={x.mirror} views={views} key={x.woken_at} sid={x.id} token={status.token} fontSize={status.font_size} scrollback={status.scrollback} smooth={smoothOn(status.smooth_scroll)} editor={status.editor}
              project={x.project} taskId={x.task_id} backend={x.backend} visible={showing} program={x.program ?? ''} autoFocus={(beside || on && !right) && level === 'chat' && !pageOn}
              onInput={() => typing.tick(x.id)}
              onEnded={() => { void restoreQ.refetch() }}
              onTitle={(title) => noteOscTitle(x.id, title)}
              hooks={layer.hooks} bind={layer.bind}
              onZoom={(d) => void termAct.setting({ 'terminal.font_size': Math.max(10, Math.min(22, status.font_size + d)) })} /></Suspense>
          )}
        </MessageLayer>
        )}
        </div>
      </div>
    )
  }
  const placeholder = front ? null : active ? (
    isAsleep(active) ? (
      <div className="h-full flex flex-col items-center justify-center gap-10" style={{ background: 'var(--term-ground)', color: 'var(--term-text)' }}>
        <span className="text-13">{t('{name} is asleep: the agent is stopped, the chat is kept.', { name: active.label })}</span>
        {recoveryOf(active)}
        {canSleep && !owner && <button type="button" className="aq-btn solid" onClick={() => void sleepOne(active, false)}><Sun size={12} />{t('Wake')}</button>}
      </div>
    ) : (
      <div className="h-full flex flex-col items-center justify-center gap-10" style={{ background: 'var(--term-ground)', color: 'var(--term-text)' }}>
        <span className="text-13">{t('{name} ended.', { name: active.label })}</span>
        {recoveryOf(active)}
        <span className="flex gap-6">
          {canSleep && !owner && <button type="button" className="aq-btn solid" onClick={() => void sleepOne(active, false)}><RotateCcw size={12} />{t('Start it again')}</button>}
          <button type="button" className="aq-btn line" style={ON_TERM} onClick={() => {
            if (status.open_shell) void termAct.wake(active.id, true).then(refocus)
            else { setReopened(active.id); refocus() } // Older servers open the shell on attach.
          }}><SquareTerminal size={12} />{t('Open a shell in it')}</button>
          <button type="button" className="aq-btn line" style={ON_TERM} onClick={() => void act.close(active.id)}><X size={12} />{t('Close the terminal')}</button>
        </span>
      </div>
    )
  ) : (
    <div className="h-full flex flex-col items-center justify-center gap-10" style={{ background: 'var(--term-ground)', color: 'var(--term-muted)' }}>
      <span className="text-13">{!loaded ? '' : kind === 'chat' ? t('This terminal is gone.') : t('No terminal in this workspace.')}</span>
      {drafts.data?.force_delivery_notice && <ForceDeliveryNotice notice={drafts.data.force_delivery_notice} />}
      {loaded && kind !== 'chat' && <button type="button" className="aq-btn solid" onClick={() => void newTerminal('shell')}><Plus size={12} />{t('New terminal')}</button>}
    </div>
  )
  const pageEl = graph && teamStrip.view ? <TeamGraph key={JSON.stringify([teamStrip.view.project, graph.id])} view={teamStrip.view} team={graph} open={go} watch={teamStrip.watch} docked /> : pageOn === 'new' ? (
    <NewChatPage where={status.projects?.[projectHere] || projectHere}
      options={startOptions(offeredAgents(installed.data ?? null, currentAgent), (a) => { closePage('new'); void openAgent(a) })} />
  ) : pageOn === 'agents' ? (
    <AgentsPage teamMode={teamStrip.mirrors} project={projectHere} now={nowMs} liveOf={liveOf}
      onGo={(sid) => go(sid)}
      onWake={(sid) => { const x = byId.get(sid); if (x) void sleepOne(x, false).then(() => go(sid)) }}
      onResume={resumeFromPage} many={resumeMany} />
  ) : pageOn === 'close' ? (
    <ClosePage sessions={sessions} titleOf={titleOf} ws={ws} canSleep={canSleep} world={closeWorld}
      wsOf={(x) => { const id = wsIdOf(x, groups); return { id, name: workspaces.find((w) => w.id === id)?.name ?? '' } }} />
  ) : null
  // overflow-clip, not -hidden: a hidden box is still a scroll container, and
  // the All level's scale(1.05) overflows it by 14 px; the browser scrolled it
  // (a message collapsed in the reader), hiding the terminal's top row under
  // the tab strip. A clipped box cannot scroll.
  const body = (
    <div className="relative min-h-0 overflow-clip" style={{ width: termW, height: bodyH }} data-level={level}>
      {kind !== 'chat' && (
        <div className="absolute inset-0" style={{ background: 'var(--r2-over)', opacity: level === 'chat' ? 0 : 1, transition: `opacity ${dur}ms var(--aq-ease)`, pointerEvents: level === 'chat' ? 'none' : 'auto', visibility: showLevels ? 'visible' : 'hidden' }}
          aria-hidden={level === 'chat'}>
          <div className="absolute inset-0 flex flex-col">
            <nav className="shrink-0 flex items-center gap-6 px-12 text-12" style={{ height: CRUMB }} aria-label={t('Where you are')}>
              {kind === 'main' && <button type="button" data-nodrag className="aq-btn" data-on={level === 'all'} onClick={() => setLevel('all')}>{t('All workspaces')}</button>}
              {kind === 'main' && <ChevronRight size={12} className="aq-ink3" />}
              <button type="button" data-nodrag className="aq-btn" data-on={level === 'ws'} style={{ opacity: level === 'all' ? 0.55 : 1 }} onClick={() => setLevel('ws')}>{wsObj?.name}</button>
              <ChevronRight size={12} className="aq-ink3" style={{ opacity: 0.55 }} />
              <button type="button" data-nodrag className="aq-btn" style={{ opacity: 0.55 }} onClick={() => { setLevel('chat'); refocus() }}>{active?.label ?? '—'}</button>
              <span className="ml-auto text-10 aq-ink3 font-mono">Esc {level === 'all' ? t('back to the workspace') : t('back to the terminal')}</span>
            </nav>
            <div className="flex-1 min-h-0 relative">
              <div className="absolute inset-0" style={{ transform: level === 'all' ? 'scale(0.94)' : 'none', opacity: level === 'all' ? 0 : 1, transition: `transform ${dur}ms var(--aq-ease), opacity ${dur}ms`, pointerEvents: level === 'ws' ? 'auto' : 'none' }}>
                {showLevels && <WsLevel ws={wsObj} current={active?.id ?? ''} on={level === 'ws'} cols={cols} canSleep={canSleep}
                  onChat={go} onWake={(id) => { const s = byId.get(id); if (s) void sleepOne(s, false) }}
                  onSleepWs={(a) => { if (wsObj) void sleepWs(wsObj, a) }} onDetach={() => detachWs(ws)}
                  onMenu={wsObj?.kind === 'group' && canGroup ? () => setMenu({ kind: 'group', ws }) : undefined} />}
              </div>
              {kind === 'main' && (
                <div className="absolute inset-0" style={{ transform: level === 'all' ? 'none' : 'scale(1.05)', opacity: level === 'all' ? 1 : 0, transition: `transform ${dur}ms var(--aq-ease), opacity ${dur}ms`, pointerEvents: level === 'all' ? 'auto' : 'none' }}>
                  {showLevels && <AllLevel workspaces={workspaces} current={active?.id ?? ''} cols={cols} onWs={(id) => goWs(id, 'ws')} onChat={go}
                    onIdle={(id) => goWs(id)} onNewShell={(code) => void newTerminal('shell', code)}
                    onNewSpace={canGroup ? async (name, color) => { const g = await act.newGroup(name, color); if (g) { goWs(groupWs(g.id)); flash(t('New workspace {name}', { name: g.name })) } } : undefined} />}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
      <div className="absolute inset-0 origin-top-left aqua-stage flex flex-col" style={{
        transform: level === 'chat' ? 'none' : zoomTo, opacity: level === 'chat' ? 1 : 0,
        transition: `transform ${dur}ms var(--aq-ease), opacity ${Math.round(dur * 0.7)}ms`, pointerEvents: level === 'chat' ? 'auto' : 'none',
        willChange: instant || settled ? undefined : 'transform', background: 'var(--term-ground)',
      }}>
        {!pageOn && owner && (stopped || resumeResult) && <div className="flex items-center gap-8 px-8 py-4">
          {stopped && <button type="button" className="aq-btn line" disabled={!!resumeDisabled || resumeResult?.pending}
            onClick={() => void resumeTab()}><RotateCcw size={12} />{t('Resume {name}', { name: owner })}</button>}
          <span role="status" className="text-12">{resumeResult?.text || resumeDisabled}</span>
        </div>}
        {!pageOn && !owner && active?.moved_agent && active?.moved_to && <div className="flex items-center gap-8 px-8 py-4">
          <span role="status" className="text-12">
            {t('Chat {name} moved to {tab}', { name: active.moved_agent, tab: active.moved_to_label || active.moved_to })}
          </span>
          {sessions.some((s) => s.id === active.moved_to) && (
            <button type="button" className="aq-btn line" onClick={() => go(active.moved_to!)}>{t('Open tab')}</button>
          )}
        </div>}
        <div className="relative flex-1 min-h-0">
        {kept.map(screenOf)}
        {mirrors.filter(screenable).map(screenOf)}
        {!front && <div className="absolute inset-0 aqua-screen" style={right ? { right: '50%' } : undefined}>{placeholder}</div>}
        </div>
        {pageOn && <div className="absolute inset-0 z-[5]" data-aqua-page={pageOn}>{pageEl}</div>}
      </div>
    </div>
  )

  /* ---------------------------------------------------------- the frame */
  const leftSeated = (['right', 'left'] as const).filter((k) => sides[k] && at[k] === 'left')
  const rightSeated = (['right', 'left'] as const).filter((k) => sides[k] && at[k] === 'right')
  const settings = settingsOpen && <WindowSettings {...layout} instant={instant} setInstant={setInstant}
    native={native && kind !== 'chat'} mode={sidebarMode} setMode={setSidebarMode}
    onClose={toggleSettings} keys={<KeyHints compact />} />
  const panel = (k: Side) => (
    <aside key={k} className={`shrink-0 min-w-0 overflow-hidden ${instant ? '' : k === 'left' ? 'r2-side-l' : 'r2-side-r'}`} aria-label={k === 'left' ? t(settingsOpen ? 'Window settings' : 'Left sidebar') : t('Right sidebar')}
      style={{ width: native ? (k === 'left' ? lw : rw) : (k === 'left' ? LW : RW), height: strip + bodyH,
        paddingTop: fixedSidebarControls && folded ? strip : undefined,
        background: 'var(--aq-panel)', borderLeft: '1px solid var(--aq-line)', borderRight: '1px solid var(--aq-line)' }}>
      {k === 'left'
        ? <><div hidden={settingsOpen} className="h-full"><LeftSidebar workspaces={workspaces} ws={ws} active={active?.id ?? ''} canSleep={canSleep} onChat={go} onWs={(id) => goWs(id)}
            onSleep={(s, a) => void sleepOne(s, a)} onSleepWs={(w, a) => void sleepWs(w, a)} onNew={(r) => void newTerminal(r)} plus={<PlusButton {...plusProps} look="side" />}
            onGroupMenu={(w) => setMenu({ kind: 'group', ws: w.id })} /></div>{settings}</>
        : <RightSidebar s={active} project={active?.project ?? (kind !== 'chat' && wsObj?.kind === 'project' ? wsObj.key : '')} agent={activeAgentId}
            tab={rtab} setTab={setRtab} workspaces={workspaces} onChat={go} onResume={(a) => void resume(a)} onFork={(m) => void fork(m)} />}
    </aside>
  )
  const toggleBtn = (side: Side) => {
    const on = sides[side]
    const away = !native && on && at[side] !== side
    const label = side === 'left' ? t('Left sidebar') : t('Right sidebar')
    const hint = side === 'left'
      ? (away ? t('Left sidebar (alt+[) — opened on the right: no room on the left') : t('Left sidebar (alt+[)'))
      : (away ? t('Right sidebar (alt+]) — opened on the left: no room on the right') : t('Right sidebar (alt+])'))
    const edge = side === 'left' ? 'left' : 'right'
    const activate = () => side === 'left' && settingsOpen ? toggleSettings() : toggle(side)
    // Folded: a small rectangle at the end of the tab strip, half as wide.
    if (folded) return (
      <button type="button" data-nodrag data-toggle={side} data-in="strip" aria-pressed={on} aria-label={label} title={hint}
        className={`absolute rounded-[2px] hover:opacity-100 ${fixedSidebarControls ? 'z-[2]' : ''}`}
        style={{ [edge]: INSET, top: Math.round((strip - 14) / 2), width: 12, height: 14, opacity: on ? 1 : 0.6,
          background: on ? 'var(--brand)' : 'transparent', border: `1.5px solid ${on ? 'var(--brand)' : 'var(--text-tertiary)'}` }} onClick={activate} />
    )
    return (
      <button type="button" data-nodrag data-toggle={side} aria-pressed={on} aria-label={label} title={hint}
        className="absolute inline-flex items-center justify-center rounded-[6px] hover:bg-[var(--aq-hover)]"
        style={{ [edge]: (side === 'left' ? headerLeft : headerRight) + INSET, top: Math.max(0, (bar - 24) / 2), width: 24, height: Math.min(24, bar) }} onClick={activate}>
        {side === 'left' ? <PanelLeft size={14} style={{ color: on ? 'var(--brand)' : undefined }} /> : <PanelRight size={14} style={{ color: on ? 'var(--brand)' : undefined }} />}
        {away && <span className={`absolute text-11 font-semibold ${side === 'left' ? '-right-10' : '-left-10'}`} style={{ color: 'var(--brand)' }} aria-hidden>{side === 'left' ? '▸' : '◂'}</span>}
      </button>
    )
  }
  const foldedToggles = kind !== 'chat' && folded && <>{toggleBtn('left')}{toggleBtn('right')}</>

  const tabMenuS: WindowTab | undefined = menu?.kind === 'tab'
    ? views?.inWorkspace(ws, byId.get(menu.id)) ?? byId.get(menu.id) : undefined
  const sourceTab = tabMenuS && sourceOf(tabMenuS)
  const accessTarget = tabMenuS && teamStrip.view?.agents.find(a =>
    a.terminal === tabMenuS.id && a.id === (tabInfo?.[tabMenuS.id]?.agent_id || tabMenuS.agent_id))
  const groupMenuWs = menu?.kind === 'group' ? workspaces.find((w) => w.id === menu.ws) : undefined
  const tabGroupMenu = menu?.kind === 'tabGroup' ? projectGroups.find((g) => g.id === menu.id) : undefined

  const frame = (
    <div data-aqua-frame className={`absolute flex flex-col ${native ? '' : 'r2-win'}`} role="dialog" aria-label={`${t('Window')}: ${kind === 'main' ? 'SP Aqua' : title}`}
      data-folded={folded || undefined} data-sidebar-mode={native ? sidebarMode : undefined}
      style={native ? { left: 0, top: 0, width: fixedSidebarControls ? '100%' : lw + termW + rw, height: frameH } : { left: termX - lw, top: MARGIN, height: frameH }}>
      {/* A fixed border inside the title row would inherit its native drag region. */}
      {health && native && healthEdge && <span aria-hidden data-health-edge className="fixed inset-0 pointer-events-none z-[1]" style={{ boxShadow: `inset 0 0 0 1px ${healthEdge}` }} />}
      <div className={`flex flex-col h-full ${native ? 'overflow-clip' : 'overflow-hidden rounded-[8px]'}`} style={native ? undefined : {
        boxShadow: 'var(--shadow-lg)', border: `1px solid ${health && healthEdge ? healthEdge : 'var(--border-strong)'}`, borderTop: kind !== 'main' && wsObj ? `3px solid ${lane(wsObj.color)}` : undefined,
      }}>
        {/* the title row: folds to a 12px strip */}
        <div data-window-title data-compact={layout.prefs.titleScale > 1 || undefined} className={`relative shrink-0 select-none ${native ? 'aq-app-drag' : ''}`} style={{ height: bar, background: 'var(--r2-bar)', color: 'var(--r2-bar-ink)', transition: instant || dashboardShown ? undefined : 'height 120ms var(--aq-ease)', borderTop: native && kind !== 'main' && wsObj ? `3px solid ${lane(wsObj.color)}` : undefined }}
          onPointerDown={onBarDown} onDoubleClick={(e) => { if (!(e.target as HTMLElement).closest('button') && Date.now() - unfoldedAt.current > 600) { setFolded(!folded); refocus() } }}>
          {health && <HealthTint />}
          {kind !== 'chat' && !folded && toggleBtn('left')}
          {!folded && (
            <div className="absolute inset-y-0" data-window-title-controls style={{
              left: headerLeft + (kind === 'chat' ? 8 : 36), right: headerRight + (kind === 'chat' ? 8 : 36) + (native ? WINDOW_BUTTONS_W : 0),
            }}>
              <TitleRowRefocus.Provider value={refocus}>
              <div className="grid h-full items-center gap-4" data-window-title-grid>
                <span className="flex min-w-0 items-center gap-2">
                  <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={t('Window settings')} title={t('Window settings')}
                    aria-expanded={settingsOpen} onClick={toggleSettings}><Settings size={13} /></button>
                  {kind === 'main' && services?.length && !showRestore ? (
                    <ServicesMenu services={services} />
                  ) : null}
                  <ResourceMeter />
                  <UsageSquare />
                  <TitleClock zones={layout.prefs.clockZones} onZones={(clockZones) => layout.update({ clockZones })} />
                  <TimeSquare project={active?.project ?? ''} prefs={layout.prefs} sessionShown={!!health && layout.prefs.showSessionTimer} />
                  {health && layout.prefs.showSessionTimer && <TimerSlot folded={false} project={active?.project ?? ''} />}
                </span>
                <span className="truncate text-center text-13 pointer-events-none" data-window-name>{title}</span>
                <span className="flex min-w-0 items-center justify-end gap-2" data-window-actions>
                  <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={t('Fold the title row (alt+T)')} title={t('Fold the title row (alt+T)')} onClick={() => { setFolded(true); refocus() }}><ChevronUp size={14} /></button>
                  {kind !== 'chat' && (
                    <button type="button" data-nodrag data-title-action className="aq-btn shrink-0" aria-pressed={level !== 'chat'} onClick={cycle}
                      title={t('Workspaces: the chat, its workspace, every workspace (Ctrl+Shift+↑)')} aria-label={t('Workspaces')}>
                      <LayoutGrid size={13} />{wsObj && <span data-title-action-label className="text-11 max-w-[120px] truncate">{wsObj.name}</span>}
                      {waitingHere > 0 && <span data-title-action-label className="text-11 font-semibold" style={{ color: 'var(--aq-wait)' }}>● {waitingHere}</span>}
                    </button>
                  )}
                  {hasDashboard && (
                    <button type="button" data-nodrag data-title-action className="aq-btn line shrink-0"
                      aria-label={dashboardShown ? t('Terminal') : t('Dashboard')}
                      title={dashboardShown ? t('Terminal') : t('Dashboard')}
                      onClick={() => {
                        setMenu(null)
                        if (dashboardShown) returnToTerminal()
                        else dashboard.show(true)
                      }}>
                      {dashboardShown ? <SquareTerminal size={13} /> : <PanelsTopLeft size={13} />}
                      <span data-title-action-label className="text-11">{dashboardShown ? t('Terminal') : t('Dashboard')}</span>
                    </button>
                  )}
                  {hasHandovers && (
                    <button type="button" data-nodrag data-title-action data-handover-switch className="aq-btn line shrink-0"
                      aria-label={handoversShown ? t('Terminal') : t('Handovers')}
                      title={handoversShown ? t('Terminal') : t('Handovers')}
                      onClick={() => {
                        setMenu(null)
                        if (handoversShown) returnToTerminal()
                        else { setHandoversOpened(true); dashboard.showHandovers() }
                      }}>
                      {handoversShown ? <SquareTerminal size={13} /> : <ClipboardCheck size={13} />}
                      <span data-title-action-label className="text-11">{handoversShown ? t('Terminal') : t('Handovers')}</span>
                    </button>
                  )}
                </span>
              </div>
              </TitleRowRefocus.Provider>
            </div>
          )}
          {!folded && native && (
            <span className="absolute inset-y-0 flex items-center justify-end gap-1" data-window-buttons
              style={{ right: headerRight + (kind === 'chat' ? 8 : 36), width: WINDOW_BUTTONS_W }}>
              <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={t('Minimise')} title={t('Minimise')} onClick={() => post({ op: 'minimize' })}><Minus size={13} /></button>
              <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={fullscreenLabel} title={fullscreenLabel} onClick={() => post({ op: 'fullscreen' })}>{fullscreen ? <Minimize size={13} /> : <Maximize size={13} />}</button>
              <button type="button" data-nodrag className="aq-btn icon shrink-0" aria-label={t('Close the window')} title={t('Close the window')} onClick={() => post({ op: 'close' })}><X size={13} /></button>
            </span>
          )}
          {folded && <span className="absolute truncate text-center pointer-events-none text-9 aq-ink3"
            style={{ left: headerLeft + 40, width: Math.max(40, headerWidth - 80), lineHeight: `${bar}px` }}>{title}</span>}
          {folded && (
            /* the whole thin row unfolds on a click */
            <button type="button" data-nodrag className="absolute inset-0 w-full cursor-pointer hover:bg-[var(--aq-hover)]" aria-label={t('Unfold the title row (alt+T)')} title={t('Unfold the title row (alt+T)')}
              onClick={() => { unfoldedAt.current = Date.now(); setFolded(false); refocus() }} />
          )}
          {/* folded, the timer's value stays where its square is: the left of the row */}
          {folded && health && layout.prefs.showSessionTimer && <span className="absolute z-[2]" style={{ left: headerLeft + 40, top: 0 }}><TimerSlot folded /></span>}
          {kind !== 'chat' && !folded && toggleBtn('right')}
        </div>
        {networkDownSince && (
          <OfflineBand bandRef={bandRef} downSince={networkDownSince} standing={sessions.filter((s) => s.stall?.code === 'offline').length} />
        )}
        {dashboardShown && (
          <div className="absolute inset-x-0 bottom-0 flex items-center justify-center bg-[var(--aq-panel)]" style={{ top: contentTop }}>
            <p className="m-0 text-13 aq-ink3">{t('Loading Dashboard…')}</p>
          </div>
        )}
        {hasHandovers && (handoversShown || handoversOpened) &&
          <div className="absolute inset-x-0 bottom-0 z-10" style={{ top: contentTop, visibility: handoversShown ? undefined : 'hidden' }}
            aria-hidden={!handoversShown || undefined} {...(!handoversShown || detailShown ? { inert: '' } : {})}>
            <Handover active={handoversShown} />
          </div>}
        <DetailHost top={contentTop} refocus={refocus} openChat={openChat} hasChat={hasChat} openTab={openTab} front={activeId} />
        {/* Keep terminal geometry and xterm's live screen while the other side is up. */}
        <div className="relative flex min-h-0 flex-1" aria-hidden={!terminalShown || undefined}
          {...(!terminalShown || detailShown ? { inert: '' } : {})}
          onFocusCapture={(e) => {
            if (e.target instanceof HTMLTextAreaElement && e.target.matches('.xterm-helper-textarea')) terminalInput.current = e.target
          }}
          style={{ background: 'var(--aq-panel)', visibility: !terminalShown ? 'hidden' : undefined }}>
          {leftSeated.map(panel)}
          <div className="flex flex-col min-w-0 relative" style={{ width: termW }}>
            {stripEl}
            {!fixedSidebarControls && foldedToggles}
            <div ref={(element) => { if (element) element.inert = pendingTerminal !== null }}>{body}</div>
            {pendingTerminal && <div className="absolute inset-x-0 bottom-0 z-[19] flex flex-col" style={{ top: strip }}>
              <TerminalLimitPanel pending={pendingTerminal} className="flex-1" />
            </div>}
            {health && <HealthLayer top={strip} />}
            {health && <TimerCalls top={strip} />}
          </div>
          {rightSeated.map(panel)}
          {kind === 'chat' && settingsOpen && <aside aria-label={t('Window settings')} className="absolute inset-y-0 left-0 z-20 w-[236px] max-w-full bg-base">{settings}</aside>}
          {fixedSidebarControls && foldedToggles}
        </div>
      </div>

      {menu && menu.kind !== 'keys' && <button type="button" aria-label={t('Close the menu')} tabIndex={-1} className="fixed inset-0 z-[35] cursor-default" onClick={() => { setMenu(null); refocus() }} />}
      {tabMenuS && menu?.kind === 'tab' && (
        <Float label={tabMenuS.label} className="w-[280px] overflow-y-auto [&>*]:shrink-0"
          style={{ left: Math.max(0, Math.min(menu.x, lw + termW - 284)), top: contentTop + strip + 2, maxHeight: vp.h - contentTop - strip - 6 }}>
          <span className="aq-label px-6 py-4 truncate">{titleOf(tabMenuS)}</span>
          {menu.form === 'rename' ? (
            <form className="p-4" onSubmit={(e) => { e.preventDefault(); const v = String(new FormData(e.currentTarget).get('label') ?? '').trim(); if (v) void act.rename(tabMenuS.id, v); setMenu(null); refocus() }}>
              <input name="label" autoFocus defaultValue={titleOf(tabMenuS)} aria-label={t('Name')} maxLength={80}
                className="w-full h-[26px] px-8 rounded-[6px] text-12 outline-none" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border-default)', color: 'var(--text-primary)' }} />
            </form>
          ) : menu.form === 'group' ? (
            <GroupForm submit={t('Make the group')} onSubmit={async (name, color) => {
              setMenu(null)
              refocus()
              const project = wsObj?.kind === 'project' ? wsObj.key : undefined
              const g = await act.newGroup(name, color, project)
              if (!g || !await act.setGroup(tabMenuS.id, g.id)) return
              if (project === undefined) {
                select(groupWs(g.id), tabMenuS.id)
                flash(t('New workspace {name} with {chat}', { name: g.name, chat: tabMenuS.label }))
              } else {
                flash(t('New tab group {name}', { name: g.name }))
              }
            }} />
          ) : (
            <>
              <Item autoFocus onClick={() => setMenu({ ...menu, form: 'rename' })}>{t('Rename…')}</Item>
              {accessTarget && <Item onClick={() => { setMenu(null); setAccessRef(accessTarget.sessionRef) }}>{t('Role and permissions')}</Item>}
              {canSleep && tabMenuS.state !== 'ended' && <Item onClick={() => { setMenu(null); void sleepOne(tabMenuS, !isAsleep(tabMenuS)) }}>{isAsleep(tabMenuS) ? t('Wake') : t('Sleep: the agent stops, the chat stays')}</Item>}
              {!tabMenuS.mirror && canGroup && <Item onClick={() => setMenu({ ...menu, form: 'group' })}>{t('New group from this tab')}…</Item>}
              {!tabMenuS.mirror && canGroup && moveTargets(tabMenuS, groups).map((g) => (
                <Item key={g.id} onClick={async () => {
                  setMenu(null)
                  refocus()
                  if (!await act.setGroup(tabMenuS.id, g.id)) return
                  if (g.project !== undefined) collapseGroup(g.id, false)
                  flash(t('{chat} moved to {name}', { chat: tabMenuS.label, name: g.name }))
                }}>
                  <Swatch w={g} />{g.project === undefined ? `${t('Move to')} ${g.name}` : t('Add to tab group {name}', { name: g.name })}</Item>
              ))}
              {canGroup && tabMenuS.group && (
                <Item onClick={async () => {
                  setMenu(null)
                  refocus()
                  if (!await act.setGroup(tabMenuS.id, '')) return
                  if (!projectGroups.some((g) => g.id === tabMenuS.group)) {
                    select(projectWs(tabMenuS.project), tabMenuS.id)
                    flash(t('{chat} is back in {name}', { chat: tabMenuS.label, name: tabMenuS.project }))
                  }
                }}>
                  {projectGroups.some((g) => g.id === tabMenuS.group) ? t('Remove from tab group') : `${t('Out of the group, back to')} ${tabMenuS.project}`}</Item>
              )}
              {kind !== 'chat' && front && (tabMenuS.id === activeId
                ? <Item onClick={() => void newTerminalOnRight(tabMenuS)}>{t('Open a new terminal on the right')}</Item>
                : right?.id !== tabMenuS.id && screenable(tabMenuS) && <Item onClick={() => showRight(tabMenuS.id)}>{t('Open on the right')}</Item>)}
              {kind !== 'chat' && <Item onClick={() => detachChat(tabMenuS.id)}>{t('Detach into its own window')}</Item>}
              {(tabInfo?.[tabMenuS.id]?.agent_id || tabMenuS.agent_id) && (() => {
                const openedMenu = menu
                const menuAgentId = tabInfo?.[tabMenuS.id]?.agent_id || tabMenuS.agent_id || ''
                const menuProject = tabMenuS.project
                return (
                  <TabMemoryItems
                    key={`${tabMenuS.id}:${menuProject}:${menuAgentId}`}
                    agentId={menuAgentId}
                    project={menuProject}
                    onPicked={(msg, stillMounted) => {
                      if (stillMounted) {
                        let shouldRefocus = false
                        setMenu((cur) => {
                          if (cur === openedMenu) {
                            shouldRefocus = true
                            return null
                          }
                          return cur
                        })
                        if (shouldRefocus) refocus()
                      }
                      flash(msg)
                    }}
                  />
                )
              })()}
              {views && tabMenuS.agent_id && roleOf(tabMenuS) === 'chat' && (tabMenuS.mirror || screenable(tabMenuS)) ?
                <Suspense fallback={null}><ViewMenu key={keyOf(tabMenuS)} tab={tabMenuS} count={views.count(tabMenuS.id)}
                  open={kind !== 'main' ? undefined : project => {
                    views.open(tabMenuS, project)
                    const original = byId.get(tabMenuS.id)
                    visit(original?.project === project ? wsIdOf(original, groups) : projectWs(project), tabMenuS.id)
                  }}
                  back={sourceTab ? () => visit(wsIdOf(sourceTab, groups), sourceTab.id) : undefined}
                  close={() => closeView(tabMenuS)}
                  finish={() => { setMenu(null); void act.close(tabMenuS.id).then(refocus) }} /></Suspense> :
                <Item onClick={() => { setMenu(null); void act.close(tabMenuS.id).then(refocus) }}>{t('Close the terminal')}</Item>}
            </>
          )}
        </Float>
      )}
      {bulk && menu?.kind === 'tabSelection' && (
        <Float label={t('Selected tabs')} className="w-[280px]"
          style={{ left: Math.max(0, Math.min(menu.x, lw + termW - 284)), top: contentTop + strip + 2 }}>
          <span className="aq-label px-6 py-4">{t('Selected tabs: {count}', { count: bulk.count })}</span>
          {bulk.tabs.length !== bulk.count ? <span className="px-6 py-4 text-12">{t('The selection changed. Select the tabs again.')}</span>
            : menu.naming ? <GroupForm submit={t('Make the group')} onSubmit={async (name, color) => {
              setMenu(null)
              refocus()
              const group = await act.newGroup(name, color, bulk.project, menu.ids)
              if (!group) return
              setTabSelection((current) => current === selection ? undefined : current)
              flash(t('New tab group {name}', { name: group.name }))
            }} /> : <>
              <Item autoFocus onClick={() => setMenu({ ...menu, naming: true })}>{t('Group selected tabs')}…</Item>
              {projectGroups.filter((g) => bulk.tabs.some((s) => s.group !== g.id)).map((g) => (
                <Item key={g.id} onClick={async () => {
                  setMenu(null)
                  refocus()
                  if (!await act.moveTabs(menu.ids, bulk.project, g.id)) return
                  setTabSelection((current) => current === selection ? undefined : current)
                  collapseGroup(g.id, false)
                }}><Swatch w={g} />{t('Add to tab group {name}', { name: g.name })}</Item>
              ))}
              {bulk.tabs.some((s) => s.group) && <Item onClick={async () => {
                setMenu(null)
                refocus()
                if (await act.moveTabs(menu.ids, bulk.project, '')) setTabSelection((current) => current === selection ? undefined : current)
              }}>{t('Remove selected tabs from groups')}</Item>}
            </>}
        </Float>
      )}
      {tabGroupMenu && menu?.kind === 'tabGroup' && (
        <Float key={tabGroupMenu.id} label={tabGroupMenu.name} className="w-[280px]"
          style={{ left: Math.max(0, Math.min(menu.x, lw + termW - 284)), top: contentTop + strip + 2 }}>
          <GroupForm initial={tabGroupMenu} submit={t('Save')} onSubmit={(name, color) => {
            setMenu(null)
            refocus()
            void act.editGroup(tabGroupMenu.id, { name, color })
          }} />
          <Item onClick={() => {
            setMenu(null)
            refocus()
            void act.removeGroup(tabGroupMenu.id).then(() => collapseGroup(tabGroupMenu.id, false))
          }}><X size={12} />{t('Ungroup tabs')}</Item>
        </Float>
      )}
      {groupMenuWs && (
        <GroupMenu ws={groupMenuWs} style={{ left: lw + 40, top: contentTop + strip + 6 }} canSleep={canSleep}
          asleep={groupMenuWs.sessions.length > 0 && groupMenuWs.sessions.filter((s) => roleOf(s) !== 'server').every(isAsleep)}
          onEdit={(name, color) => void act.editGroup(groupMenuWs.key, { name, color })}
          onRemove={() => { void act.removeGroup(groupMenuWs.key); if (ws === groupMenuWs.id) select('', picked) }}
          onDetach={() => detachWs(groupMenuWs.id)} onSleep={(a) => void sleepWs(groupMenuWs, a)}
          onClose={() => { setMenu(null); refocus() }} />
      )}
      {menu?.kind === 'keys' && <Keys onClose={() => { setMenu(null); refocus() }} />}
      {teamStrip.view && access && <Access key={accessRef} view={teamStrip.view} agent={access}
        close={() => { setAccessRef(''); refocus() }} />}
      {agentConfirm && <Modal key={agentConfirm.seq} label={agentConfirm.tab ? t('Wake agent terminal') : t('Resume agent terminal')}
        onClose={cancelAgentTerminal} isolateKeys>
        <h2 className="mt-0 mb-8 text-14">{agentConfirm.tab ? t('Wake agent terminal') : t('Resume agent terminal')}</h2>
        <p className="m-0 text-12 break-words">{agentConfirm.agent}</p>
        {agentConfirm.tab && <p className="my-4 text-12 break-words">
          {agentConfirm.tab.label || agentConfirm.tab.id} · {agentConfirm.tab.id}
        </p>}
        <p className="my-4 text-12 break-all">{t('Terminal folder: {path}', { path: agentConfirm.cwd })}</p>
        {agentConfirm.tab && !agentConfirm.tab.wake && <p className="my-4 text-12">
          {t('The shell profile may change the working folder.')}
        </p>}
        <div className="mt-14 flex justify-end gap-8">
          <button type="button" autoFocus className="aq-btn" onClick={cancelAgentTerminal}>{t('Cancel')}</button>
          <button type="button" className="aq-btn solid" onClick={(event) => {
            if (event.nativeEvent.isTrusted) void confirmAgentTerminal()
          }}>{agentConfirm.tab ? t('Wake terminal') : t('Resume terminal')}</button>
        </div>
      </Modal>}
      {showRestore && <RestoreCard rows={restoreRows} results={restoreOut} progress={restoreProgress} failedRequest={restoreFailed} running={restoring || !!restoreProgress} services={services ?? undefined} onRun={() => void runRestore()} onActive={teamStrip.mirrors ? () => void runRestore(true) : undefined} onClose={() => { setRestoreShut(true); refocus() }} />}
      {flashText && (
        <div key={flashText.n} role="status" className="absolute bottom-16 left-1/2 -translate-x-1/2 z-[50] rounded-[999px] px-14 py-6 text-12 aq-fade"
          style={{ background: 'var(--bg-base)', border: '1px solid var(--border-default)', boxShadow: 'var(--shadow-md)', color: 'var(--text-primary)' }}>{flashText.text}</div>
      )}
    </div>
  )

  return (
    <div className="aq fixed inset-0 overflow-clip" data-v="j" data-scheme={scheme.id} data-scheme-scope={scheme.scope} style={{ ...scheme.style, background: native ? 'var(--aq-panel)' : 'var(--r2-wall)' }}>
      <DashboardRecord.Provider value={hasDashboard ? dashboard.openRecord : null}><PingAgents.Provider value={pingAgents}>{frame}</PingAgents.Provider></DashboardRecord.Provider>
    </div>
  )
}

function KeyHints({ compact = false }: { compact?: boolean }) {
  const rows: Array<[string, string]> = [
    ['Ctrl Shift ↑', t('zoom out: the workspace, then every workspace')], ['Ctrl Shift ↓', t('zoom back in')], ['Esc', t('back one level in the overview')],
    ['alt [', t('left sidebar')], ['alt ]', t('right sidebar')], ['alt T', t('fold or unfold the title row')], ['alt W', t('next chat waiting on you')],
    ['alt N', t('new terminal: the list')], ['Ctrl Shift T', t('new terminal: a shell in the project')], ['alt 1…9', t('the tab with that number')], ['alt /', t('these keys')],
    ['alt', t('held: each tab\'s branches, tasks and minutes waited')], [t('Ctrl+click +'), t('the list of what to open; keys 1–9 pick')],
    [t('double click a tab'), t('rename it')],
    [t('right-click a tab'), t('its menu: rename, sleep, group, detach, close')], ['Shift F10', t('the focused tab\'s menu')],
    ['Shift+click / Shift+← →', t('Select a range of tabs to group')],
    ['Shift+drag', t('Select terminal text over a program that captures the mouse')],
  ]
  return (
    <dl className={`m-0 grid gap-x-24 gap-y-6 ${compact ? 'grid-cols-1' : 'grid-cols-2'}`}>
      {rows.map(([k, what]) => (
        <div key={k} className={`gap-6 text-12 ${compact ? 'grid' : 'flex items-center'}`}>
          <dt className="w-[110px] shrink-0 flex gap-2 flex-wrap">{k.split(' ').map((x) => <kbd key={x} className="aq-kbd">{x}</kbd>)}</dt>
          <dd className="m-0 aq-ink2">{what}</dd>
        </div>
      ))}
    </dl>
  )
}

function TabMemoryItems({
  agentId,
  project,
  onPicked,
}: {
  agentId: string
  project: string
  onPicked: (notice: string, stillMounted: boolean) => void
}) {
  const [mem, setMem] = useState<ChatMemoryResponse | null>(null)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  useEffect(() => {
    let activeCtrl = new AbortController()
    const load = () => {
      activeCtrl.abort()
      const ctrl = new AbortController()
      activeCtrl = ctrl
      void fetchChatMemory(agentId, project, { depth: 'log' }, ctrl.signal)
        .then((res) => {
          if (!ctrl.signal.aborted) {
            setMem(res)
            setLoadErr(null)
          }
        })
        .catch((err: unknown) => {
          if (!ctrl.signal.aborted) {
            setLoadErr(err instanceof Error && err.message ? err.message : t('Could not update chat memory'))
          }
        })
    }
    load()
    let channel: BroadcastChannel | undefined
    try { channel = new BroadcastChannel(SETTINGS_CHANNEL) } catch { /* ignore */ }
    channel?.addEventListener('message', load)
    return () => {
      activeCtrl.abort()
      channel?.removeEventListener('message', load)
      channel?.close()
    }
  }, [agentId, project])

  const state = mem?.state
  const curMode: MemoryChoiceMode | null = state ? state.chat_mode : null
  const statusText = state ? (state.enabled ? t('Memory: on') : t('Memory: off')) : t('Chat memory')
  const tip = !state
    ? (loadErr ?? undefined)
    : state.source === 'chat'
      ? (state.enabled ? t('enabled in this chat') : t('disabled in this chat'))
      : state.source === 'project'
        ? t('as in project')
        : t('as in all projects')

  const pick = async (mode: MemoryChoiceMode, label: string) => {
    if (saving) return
    setSaving(true)
    try {
      const res = await setChatMemoryMode(agentId, modeToEnabled(mode), project)
      try {
        const ch = new BroadcastChannel(SETTINGS_CHANNEL)
        ch.postMessage(null)
        ch.close()
      } catch { /* ignore */ }
      onPicked(`${res.state.enabled ? t('Memory: on') : t('Memory: off')} (${label})`, mountedRef.current)
    } catch {
      onPicked(t('Could not update chat memory'), mountedRef.current)
    } finally {
      if (mountedRef.current) setSaving(false)
    }
  }

  return (
    <div className="border-t border-[var(--aq-line)] mt-2 pt-2 flex flex-col" data-tab-memory={agentId}>
      <span className="aq-label px-6 py-2 flex items-center justify-between gap-6" title={tip}>
        <span>{statusText}</span>
      </span>
      <div className="flex items-center gap-4 px-6 pb-4">
        {([
          ['inherit', t('As in project')],
          ['on', tc('memory', 'On')],
          ['off', tc('memory', 'Off')],
        ] as const).map(([mode, label]) => (
          <button
            key={mode}
            type="button"
            disabled={saving}
            aria-pressed={curMode === mode}
            data-tab-memory-choice={mode}
            onClick={() => void pick(mode, label)}
            className={`aq-btn line !h-[22px] text-11 flex-1 justify-center ${curMode === mode ? 'font-semibold' : 'opacity-80'}`}
            style={curMode === mode ? { borderColor: 'var(--brand)', color: 'var(--text-primary)' } : undefined}
          >
            {label}
          </button>
        ))}
      </div>
    </div>
  )
}

function Keys({ onClose }: { onClose: () => void }) {
  return (
    <div className="absolute inset-0 z-[50] flex items-center justify-center" role="dialog" aria-label={t('Keys')}>
      <button type="button" aria-label={t('Close')} className="absolute inset-0 cursor-default" style={{ background: 'oklch(0 0 0 / 0.28)' }} onClick={onClose} />
      <div className="relative rounded-[12px] p-20 aq-fade w-[620px] max-w-[92%]" style={{ background: 'var(--bg-base)', border: '1px solid var(--border-default)', boxShadow: 'var(--shadow-lg)' }}>
        <div className="flex items-center mb-12"><b className="text-14">{t('Keys')}</b><button type="button" autoFocus className="aq-btn icon ml-auto" aria-label={t('Close')} onClick={onClose}><X size={14} /></button></div>
        <KeyHints />
      </div>
    </div>
  )
}

