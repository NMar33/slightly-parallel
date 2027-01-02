import { groupBy, type ReviewRequest, type Route } from './graphData'
import { MINUTE_MS } from '../../utils/dateUtils'
import type { HubView, Member, TeamView } from './view'

/** The rows of the graph, in the order work goes through a team. */
export const TIERS = ['coordinate', 'work', 'review'] as const
export type Tier = typeof TIERS[number]
/** Places a program holds. One turned off keeps its history. */
const PROGRAMS = ['check', 'off']
const CHECKING = ['review', 'consult', ...PROGRAMS]

export const isProgram = ({ purpose }: Pick<HubView, 'purpose'>) => PROGRAMS.includes(purpose)

export const tierOf = ({ purpose }: Pick<HubView, 'purpose'>): Tier =>
  purpose === 'coordinate' ? 'coordinate' : CHECKING.includes(purpose) ? 'review' : 'work'

// ---- Environment ----

export interface Island {
  key: string
  /** Absent when nobody here has a recorded workspace, or a pool is spread over several. */
  place?: Member
  /** Distinct agents in this folder. */
  agents: number
  hubs: HubView[]
}

/** Places standing in one recorded folder share one island. A path seen only in a terminal proves nothing. */
export function islandsOf(team: TeamView): Island[] {
  const islands = new Map<string, Island>()
  for (const hub of team.hubs) {
    const [first] = hub.members
    const one = first?.workspaceKind && first.workspace
      && hub.members.every(m => m.workspaceKind && m.workspace === first.workspace)
    const key = one ? 'folder:' + first.workspace : 'hub:' + hub.id
    const island = islands.get(key)
    if (island) island.hubs.push(hub)
    else islands.set(key, { key, place: one ? first : undefined, agents: 0, hubs: [hub] })
  }
  for (const island of islands.values())
    island.agents = new Set(island.hubs.flatMap(h => h.members.map(m => m.id))).size
  return [...islands.values()]
}

export interface Placed extends Island { column: number; from: number; to: number }

/**
 * Which column and rows each island takes. What holds a coordinator or a reviewer stands in the middle, so the work
 * is on both sides of it and the lines between are short. Islands of different rows share a middle column.
 */
export function arrange(islands: Island[], tiers: readonly Tier[]): Placed[] {
  const spans = islands.map(island => {
    const rows = island.hubs.map(hub => tiers.indexOf(tierOf(hub)))
    return { ...island, from: Math.min(...rows), to: Math.max(...rows) }
  })
  type Span = typeof spans[number]
  const middle: Span[][] = []
  const fits = (column: Span[], span: Span) => column.every(other => other.to < span.from || other.from > span.to)
  const put = (span: Span) => {
    const column = middle.find(taken => fits(taken, span))
    if (column) column.push(span)
    else middle.push([span])
  }
  const work = tiers.indexOf('work')
  const onlyWork = (span: Span) => span.from === work && span.to === work
  spans.filter(span => !onlyWork(span)).forEach(put)
  const sides = spans.filter(onlyWork)
  if (sides.length % 2 && middle.some(column => fits(column, sides[0]!))) put(sides.splice((sides.length - 1) / 2, 1)[0]!)
  const half = Math.ceil(sides.length / 2)
  const columns = [...sides.slice(0, half).map(span => [span]), ...middle, ...sides.slice(half).map(span => [span])]
  return columns.flatMap((column, i) => column.map(span => ({ ...span, column: i })))
}

// ---- Routes ----

export type BallKind = 'queue' | 'review' | 'changes' | 'transfer' | 'decision'
export interface Ball {
  kind: BallKind
  /** Whose turn it is. Of a decision it can be a place outside the pair. */
  holder?: string
  round?: number
  /** Other turns in this pair, each of another work or another reviewer. */
  more: number
}

export interface Pair {
  key: string
  a: string
  b: string
  /** Every route and one-time request between the two, both ways. */
  routes: Route[]
  /** Something goes, or may go, from `a` to `b`, and back. */
  forward: boolean
  back: boolean
  types: string[]
  ball?: Ball
  /** When the last round here was handed out or closed. */
  lastAt?: number
}

export const pairKey = (a: string, b: string) => JSON.stringify([a, b].sort())

const OPEN: Partial<Record<string, BallKind>> = { queued: 'queue', assigned: 'review', handover: 'transfer', escalated: 'decision' }
/** What somebody has to act on comes before what goes on by itself. */
const URGENCY: BallKind[] = ['decision', 'transfer', 'changes', 'review', 'queue']

/** Each work has rounds of its own with each reviewer, so a pass of one says nothing of another. */
function ballOf(requests: ReviewRequest[], openWork: Set<string>): Ball | undefined {
  const turns = [...groupBy(requests, r => JSON.stringify([r.work, r.from, r.to])).values()].flatMap((line): Omit<Ball, 'more'>[] => {
    const open = line.filter(r => OPEN[r.status])
    if (open.length) return open.map(r => {
      const kind = OPEN[r.status]!
      return { kind, holder: (kind === 'decision' ? r.rules?.escalation : r.to) || undefined, round: r.round }
    })
    // Findings are with the author until the next round, or until the work is over.
    const done = line.filter(r => r.status === 'completed').at(-1)
    return done?.reason === 'changes' && openWork.has(done.work) ? [{ kind: 'changes', holder: done.from, round: done.round }] : []
  })
  const [first] = turns.sort((a, b) => URGENCY.indexOf(a.kind) - URGENCY.indexOf(b.kind))
  return first && { ...first, more: turns.length - 1 }
}

/** One pair for two places, whatever goes between them. `a` is the one that stands first in the team. */
export function pairsOf(team: TeamView, routes: Route[], requests: ReviewRequest[], openWork: Set<string>): Pair[] {
  const order = new Map(team.hubs.map((hub, i) => [hub.id, i]))
  const pairs = new Map<string, Pair>()
  for (const route of routes) {
    const from = order.get(route.from), to = order.get(route.to)
    if (from === undefined || to === undefined || from === to) continue
    const key = pairKey(route.from, route.to)
    let pair = pairs.get(key)
    if (!pair) {
      const [a, b] = from < to ? [route.from, route.to] : [route.to, route.from]
      pairs.set(key, pair = { key, a, b, routes: [], forward: false, back: false, types: [] })
    }
    pair.routes.push(route)
    if (route.from === pair.a) pair.forward = true
    else pair.back = true
    const type = route.rules?.purpose
    if (type && !pair.types.includes(type)) pair.types.push(type)
  }
  for (const pair of pairs.values()) {
    const ids = new Set(pair.routes.flatMap(route => route.requests.map(r => r.id)))
    // In the order they were made, whichever route each went by.
    const own = requests.filter(r => ids.has(r.id))
    pair.ball = ballOf(own, openWork)
    const times = own.flatMap(r => r.attempts.flatMap(a => [Date.parse(a.assignedAt), Date.parse(a.closedAt)])).filter(Number.isFinite)
    if (times.length) pair.lastAt = Math.max(...times)
  }
  return [...pairs.values()]
}

const COOLING_MINUTES = 30
/** 1 just after a round, 0 half an hour later. */
export function warmth(pair: Pair, now: number) {
  if (pair.lastAt === undefined) return 0
  const age = (now - pair.lastAt) / MINUTE_MS
  return Math.min(1, Math.max(0, 1 - age / COOLING_MINUTES))
}

/** What stays lit while the pointer is on these places, or on one pair. */
export type Focus = { hubs: string[] } | { pair: string }
/** What makes a thing light up its connections, by pointer or by keyboard. */
export type Light = (focus: Focus) => Record<'onMouseEnter' | 'onMouseLeave' | 'onBlur', () => void>
  & { onFocus: (event: { target: Element }) => void }
export function lit(focus: Focus | undefined, pairs: Pair[]) {
  if (!focus) return undefined
  const own = 'pair' in focus ? pairs.filter(p => p.key === focus.pair)
    : pairs.filter(p => focus.hubs.includes(p.a) || focus.hubs.includes(p.b))
  return {
    pairs: new Set(own.map(p => p.key)),
    hubs: new Set(['hubs' in focus ? focus.hubs : [], ...own.map(p => [p.a, p.b])].flat()),
  }
}
