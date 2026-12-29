import { Suspense, lazy, useEffect, useRef } from 'react'
import { Drawer } from './features/terminal/Dock'
import { useDockShortcut } from './lib/terminal'
import { Navigate, Route, Routes, createRoutesFromElements, matchRoutes, useLocation } from 'react-router-dom'
import { ErrorBoundary, PanelBoundary } from './components/ErrorBoundary'
import { LoadingSkeleton } from './components/states'
import { useFreshness } from './lib/settings'
import { termLog } from './features/terminal/telemetry'
import { WaitingNotice } from './features/terminal/waiting'
import { SmartTimer } from './features/time/SmartTimer'
import { useApplyAppearance } from './lib/appearance'
import { useApplyTermScheme } from './features/terminal/useScheme'
import { useSidebarCollapsed } from './hooks/useSidebarCollapsed'
import { DashboardStyle } from './features/shell/DashboardStyle'
import { Sidebar } from './features/shell/Sidebar'
import { Topbar } from './features/shell/Topbar'
import { useDashboardRecordNavigation } from './features/aqua/app/dashboard'
import { isNative } from './features/aqua/app/bridge'
import { RestoreOffer } from './features/aqua/app/restoreOffer'

// The tour player loads only when the address asks for a tour (?tour=).
const LiveTour = lazy(() => import('./features/tour/LiveTour').then((m) => ({ default: m.LiveTour })))

const Overview = lazy(() => import('./pages/Overview'))
const ProjectPage = lazy(() => import('./pages/Project'))
const AgentPage = lazy(() =>
  import('./pages/AgentPage').then((m) => ({ default: m.AgentPage })),
)
const AgentsIndexPage = lazy(() => import('./pages/AgentsIndexPage'))
const SearchPage = lazy(() => import('./pages/Search'))
const GuidePage = lazy(() => import('./pages/GuidePage'))
const AboutPage = lazy(() => import('./pages/AboutPage'))
const InternalsPage = lazy(() => import('./pages/InternalsPage'))
const WaitingMessagesPage = lazy(() => import('./pages/WaitingMessagesPage'))
const ImportantPage = lazy(() => import('./pages/ImportantPage'))
const PinsPage = lazy(() => import('./pages/PinsPage'))
const MonitorPage = lazy(() => import('./pages/MonitorPage'))
const UsagePage = lazy(() => import('./pages/UsagePage'))
const AgentOpsPageRoute = lazy(() => import('./features/agentops/AgentOpsPage'))
const TerminalPageRoute = lazy(() => import('./pages/TerminalPage'))
const StatsPage = lazy(() => import('./pages/StatsPage'))
const TimePage = lazy(() => import('./pages/TimePage'))
const PromptLibraryPage = lazy(() => import('./pages/PromptLibraryPage'))
const PromptPage = lazy(() => import('./pages/PromptPage'))
const SessionsPage = lazy(() => import('./pages/SessionsPage'))
const BackupsPage = lazy(() => import('./pages/BackupsPage'))
const KanbanPage = lazy(() => import('./pages/KanbanPage'))
const HandoverRoute = lazy(() =>
  import('./features/handover/Handover').then((m) => ({ default: m.HandoverPage })),
)
const SetupPage = lazy(() => import('./pages/SetupPage'))
const SidebarSettingsPage = lazy(() => import('./pages/SidebarSettingsPage'))
const SettingsPage = lazy(() => import('./pages/SettingsPage'))
const AppearancePage = lazy(() => import('./pages/AppearancePage'))
const SprintsPage = lazy(() => import('./pages/SprintsPage'))
const FilesPage = lazy(() => import('./pages/FilesPage'))
const ArchitecturePage = lazy(() => import('./pages/ArchitecturePage'))

const TourPage = lazy(() => import('./pages/TourPage'))
const TourCustomPage = lazy(() => import('./pages/TourCustomPage'))
const TimelapsePage = lazy(() => import('./pages/TimelapsePage'))
const AgentPromptsPage = lazy(() => import('./pages/AgentPromptsPage'))
const CalendarPage = lazy(() => import('./pages/CalendarPage'))
const VisionsPage = lazy(() => import('./pages/VisionsPage'))
const EntryPointsPage = lazy(() => import('./pages/EntryPointsPage'))
const RulesPage = lazy(() => import('./pages/RulesPage'))
const ProblemsPage = lazy(() => import('./pages/ProblemsPage'))
const SkillsPage = lazy(() => import('./pages/SkillsPage'))
const ArtifactsPage = lazy(() => import('./pages/ArtifactsPage'))
const ScansPage = lazy(() => import('./pages/ScansPage'))
const StandupsPage = lazy(() => import('./pages/StandupsPage'))
const DecisionsPage = lazy(() => import('./pages/DecisionsPage'))
const PublishPage = lazy(() => import('./pages/PublishPage'))
const NotesPage = lazy(() => import('./pages/NotesPage'))
// Optional development routes are absent from public builds.
const optionalRoutes = import.meta.glob<{ routes: import('react').ReactNode }>('./*PreviewRoutes.tsx', { eager: true })
// SP Aqua, the terminal window: a page of its own, without the app's sidebar and top bar.
const TermWindow = lazy(() => import('./features/aqua/app/TermApp').then((m) => ({ default: m.TermApp })))
const NotFoundPage = lazy(() =>
  import('./pages/NotFoundPage').then((m) => ({ default: m.NotFoundPage })),
)

/** The product's pages, in the one table the router reads. */
const PAGES = (
  <>
    {/* ------------------------------- the product ---------- */}
    <Route path="/" element={<Overview />} />
    <Route path="/project/:code" element={<ProjectPage />} />
    <Route path="/agent" element={<AgentsIndexPage />} />
    <Route path="/agent/:id" element={<AgentPage />} />
    <Route path="/architecture" element={<ArchitecturePage />} />
    <Route path="/tour" element={<TourPage />} />
    {/* The studio that writes tours; /tour is the list of them. */}
    <Route path="/tour/custom" element={<TourCustomPage />} />
    {/* The timelapse studio: the project's history as a film. */}
    <Route path="/timelapse" element={<TimelapsePage />} />
    {/* Chats are read, not scanned: the workbench, not the lens list.
        The page is /chats since 2026-09-24; /sessions is the address
        it was published at and keeps answering. */}
    <Route path="/chats" element={<SessionsPage />} />
    <Route path="/sessions" element={<SessionsPage />} />
    <Route path="/calendar" element={<CalendarPage />} />
    <Route path="/visions" element={<VisionsPage />} />
    <Route path="/entrypoints" element={<EntryPointsPage />} />
    <Route path="/problems" element={<ProblemsPage />} />
    <Route path="/rules" element={<RulesPage />} />
    <Route path="/skills" element={<SkillsPage />} />
    <Route path="/artifacts" element={<ArtifactsPage />} />
    <Route path="/scans" element={<ScansPage />} />
    <Route path="/standups" element={<StandupsPage />} />
    <Route path="/decisions" element={<DecisionsPage />} />
    <Route path="/publish" element={<PublishPage />} />
    <Route path="/kanban" element={<KanbanPage />} />
    <Route path="/handover" element={<HandoverRoute />} />
    <Route path="/sprints" element={<SprintsPage />} />
    <Route path="/files" element={<FilesPage />} />
    <Route path="/guide" element={<GuidePage />} />
    <Route path="/about" element={<AboutPage />} />
    <Route path="/prompts" element={<PromptLibraryPage />} />
    <Route path="/prompts/:id" element={<PromptPage />} />
    <Route path="/internals" element={<InternalsPage />} />
    {/* Health became the lower half of Monitor; the hash (#capture, #level=…) still points into it. */}
    <Route path="/health" element={<ToMonitor />} />
    <Route path="/important" element={<ImportantPage />} />
    <Route path="/messages" element={<WaitingMessagesPage />} />
    <Route path="/pins" element={<PinsPage />} />
    {/* Notes: the long texts agents write for you, the design round's K on the server's notes. */}
    <Route path="/notes" element={<NotesPage />} />
    <Route path="/monitor" element={<MonitorPage />} />
    <Route path="/usage" element={<UsagePage />} />
    <Route path="/agentops" element={<AgentOpsPageRoute />} />
    <Route path="/terminal" element={<TerminalPageRoute />} />
    <Route path="/stats" element={<StatsPage />} />
    <Route path="/time" element={<TimePage />} />
    <Route path="/backups" element={<BackupsPage />} />
    <Route path="/setup" element={<SetupPage />} />
    <Route path="/settings" element={<SettingsPage />} />
    <Route path="/settings/prompts" element={<AgentPromptsPage />} />
    <Route path="/settings/appearance" element={<AppearancePage />} />
    <Route path="/settings/sidebar" element={<SidebarSettingsPage />} />
    <Route path="/search" element={<SearchPage />} />
    {/* Pre-redesign bookmarks: Activity became Chats. */}
    <Route path="/activity" element={<Navigate to="/chats" replace />} />

    <Route path="*" element={<NotFoundPage />} />
  </>
)
const PAGE_TABLE = [{ path: '/term' }, ...createRoutesFromElements(PAGES)]
/** The pages by their patterns: what a page may be called in the log (backend/termlog.py holds the same list). */
export const PAGE_ROUTES = PAGE_TABLE.map((r) => r.path!).filter((path) => path !== '*')

/** The page an address opens, as its pattern (`/agent/:id`), never the address; "other" when it is no page of the product. */
export function pageRoute(pathname: string): string {
  const path = matchRoutes(PAGE_TABLE, pathname)?.at(-1)?.route.path
  return path && path !== '*' ? path : 'other'
}

/**
 * App — the root shell.
 *
 *   ┌────────────┬──────────────────────────────────────────────┐
 *   │  Sidebar   │  Topbar (48px)                               │
 *   │  (240px,   ├──────────────────────────────────────────────┤
 *   │   or 56px  │                                              │
 *   │   as icons)│                                              │
 *   │            │                                              │
 *   │  brand     │            main content (max-w 1200)         │
 *   │  nav       │                                              │
 *   │  projects  │                                              │
 *   └────────────┴──────────────────────────────────────────────┘
 *
 * Routes:
 *   /               Overview
 *   /project/:code  Per-project drill
 *   /agent/:id      Agent detail
 *   /<lens>         One route per registered lens (see lenses/config)
 *   /kanban /sprints /files /search /guide /internals /setup /settings
 */
/** The freshness poll in a leaf of its own: a moving stamp must not re-render the app shell. */
function Freshness() {
  useFreshness(5_000)
  return null
}

export function App() {
  const appLocation = useLocation()
  const terminalFocus = useRef<(() => void) | null>(null)
  useDashboardRecordNavigation()
  // Which page the log's counters belong to. The log itself is started in boot.tsx.
  useEffect(() => termLog.page(pageRoute(appLocation.pathname)), [appLocation.pathname])
  // Skin, accent and interface scale — the operator's appearance choices.
  useApplyAppearance()
  // The terminal's colour scheme on the page's terminal tokens (the drawer, /term).
  const scheme = useApplyTermScheme()
  const [collapsed, toggleSidebar] = useSidebarCollapsed()
  useDockShortcut()
  // /term is a window of its own (the desktop app's, or a browser tab): no
  // sidebar, no top bar, no drawer — the terminal is the whole page.
  if (appLocation.pathname === '/term') {
    const windowParams = new URLSearchParams(appLocation.search)
    return (
      <ErrorBoundary resetKey={appLocation.pathname}>
        <Suspense fallback={null}><TermWindow restoreFocus={terminalFocus} /></Suspense>
        {/* The native decision is ready even while the terminal page loads. */}
        {isNative() && !windowParams.has('detached') && !windowParams.has('ws') && (
          <div className="aq contents" data-v="j">
            <RestoreOffer refocus={() => terminalFocus.current?.()} />
          </div>
        )}
      </ErrorBoundary>
    )
  }
  return (
    // `h-screen` and not `min-h-screen`: with a minimum, a long page makes
    // the whole row taller than the window, the sidebar grows with it, and
    // the projects at its foot can only be reached by scrolling the page —
    // which takes the board with it. Fixed height gives the nav and the
    // content a scroller each, which is what every one of them already
    // declared it wanted.
    <div className="h-screen overflow-hidden flex bg-base text-primary">
      {/* Only when the URL carries ?tour= — it walks across routes, so it
          has to live above them; without one, none of its code loads. */}
      {new URLSearchParams(appLocation.search).has('tour') && (
        <Suspense fallback={null}><LiveTour /></Suspense>
      )}
      {/* Outside the page's guard: a crash here would blank the whole app. */}
      <Freshness />
      {/* An agent that turns to you: the tab title, a live region, and — if
          you switched it on — a desktop notification. */}
      <WaitingNotice />
      {/* The smart timer: beats while you work, away notices, the reminder. */}
      <SmartTimer />
      <PanelBoundary name="Sidebar" quiet>
        <Sidebar collapsed={collapsed} onToggle={toggleSidebar} />
      </PanelBoundary>
      <div className="flex-1 min-w-0 flex flex-col">
        <PanelBoundary name="Top bar" quiet><Topbar /></PanelBoundary>
        <DashboardStyle scheme={scheme} />
        <main id="main" role="main" className="flex-1 min-w-0 min-h-0 overflow-auto">
          {/* Collapsing the sidebar is a request for room: the reading cap
              goes with it, so tables and boards take the width they were
              given instead of re-centring inside the same 1200px. */}
          <div className={`${collapsed ? 'max-w-none' : 'max-w-content'} mx-auto px-24 py-24`}>
            <Suspense fallback={<LoadingSkeleton variant="card" count={3} />}>
              <ErrorBoundary resetKey={appLocation.pathname}>
              <Routes>
                {Object.values(optionalRoutes).map(module => module.routes)}
                {PAGES}
              </Routes>
              </ErrorBoundary>
            </Suspense>
          </div>
        </main>
        {/* The terminal drawer: on every page, under it (` shows it). */}
        <PanelBoundary name="Terminal" quiet><Drawer /></PanelBoundary>
      </div>
    </div>
  )
}

function ToMonitor() {
  return <Navigate to={`/monitor${window.location.hash}`} replace />
}
