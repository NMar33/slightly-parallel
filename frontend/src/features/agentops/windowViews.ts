import type { AquaSession } from '../aqua/app/model'
import { projectWs } from '../aqua/app/model'
import { newRequestId } from '../../lib/getJson'

export interface Link {
  viewId: string
  sourceId?: string
  original: string
  agent: string
  project: string
  sid: string
}

export type WindowTab = AquaSession & { mirror?: Link }

const CHANNEL = 'sp-terminal-views'
/** Who has a seat in a team, by terminal and agent, and when the server last said so of each. */
type Seats = Record<string, { at: number; seated: boolean }>
/** The terminals a window shows in another project, or the seats, or neither: a new window asking for both. */
interface Notice { window: string; sids?: string[]; seats?: Seats }

/** Window-local links point at real sessions. Never substitute a view ID in a terminal command. */
export class WindowViews {
  links: readonly Link[] = []
  private origins = new Map<string, string>()
  private counts = new Map<string, number>()
  private mounted = new Map<string, string>()

  private readonly window = newRequestId()
  private elsewhere = new Map<string, string[]>()
  private seats: Seats = {}
  private channel?: BroadcastChannel

  constructor(private update: () => void) {
    try {
      this.channel = new BroadcastChannel(CHANNEL)
      this.channel.onmessage = ({ data }: MessageEvent<Notice>) => this.hear(data)
      this.channel.postMessage({ window: this.window } satisfies Notice)
      window.addEventListener('pagehide', this.dispose)
    } catch { /* one window at a time still works */ }
  }

  dispose = () => {
    window.removeEventListener('pagehide', this.dispose)
    this.tell([])
    this.channel?.close()
    this.channel = undefined
  }

  private tell(sids = this.links.map(link => link.sid)) {
    this.channel?.postMessage({ window: this.window, sids } satisfies Notice)
  }

  private tellSeats(seats: Seats) {
    if (Object.keys(seats).length) this.channel?.postMessage({ window: this.window, seats } satisfies Notice)
  }

  private hear({ window, sids, seats }: Notice) {
    if (seats) { this.learn(seats); return }
    if (!sids) {
      if (this.links.length) this.tell()
      this.tellSeats(this.seats)
      return
    }
    if (sids.length) this.elsewhere.set(window, sids)
    else if (!this.elsewhere.delete(window)) return
    this.update()
  }

  /** The newest word on each chat holds. Of two at one moment a seat does, so every window ends with the same. */
  private learn(seats: Seats) {
    let changed = false
    for (const [id, word] of Object.entries(seats)) {
      const known = this.seats[id]
      if (known && (word.at < known.at || (word.at === known.at && (known.seated || !word.seated)))) continue
      this.seats[id] = word
      changed ||= known?.seated !== word.seated
    }
    if (changed) this.update()
  }

  private changed() {
    this.tell()
    this.update()
  }

  /**
   * The session list as the server gave it, `at` for one read before. Every window goes by the newest answer
   * any of them got: a hidden one reads no list, and a closed one takes only its links with it.
   */
  report(sessions: AquaSession[], at?: number) {
    const said: Seats = {}
    for (const tab of sessions) {
      // The server leaves the seat out while its journal is busy. That says nothing, so it gets no time either.
      if (typeof tab.active_member !== 'boolean') continue
      const id = seatOf(tab)
      said[id] = { at: at ?? Math.max(Date.now(), (this.seats[id]?.at ?? 0) + 1), seated: tab.active_member }
    }
    this.learn(said)
    this.tellSeats(said)
  }

  seated(tab: AquaSession): boolean | undefined { return this.seats[seatOf(tab)]?.seated }

  /** The server shows one terminal either plainly or through views, so every window must choose the same. */
  mirrored(sid: string) {
    return this.links.some(link => link.sid === sid) || [...this.elsewhere.values()].some(sids => sids.includes(sid))
  }

  register(sid: string, project: string, id: string, count: number) {
    const key = JSON.stringify([sid, project])
    if (!count) {
      if (this.mounted.get(key) !== id) return
      this.mounted.delete(key)
      this.counts.delete(sid)
    } else {
      this.mounted.set(key, id)
      if (this.counts.get(sid) === count) return
      this.counts.set(sid, count)
    }
    this.update()
  }

  count(sid: string) { return this.counts.get(sid) }

  open(source: WindowTab, project: string) {
    const original = source.mirror?.original ?? source.project
    this.remember(source, { ...source, project })
    if (project === original || this.links.some(link => link.sid === source.id && link.project === project)) return
    this.links = [...this.links, { viewId: newRequestId(), sourceId: this.mounted.get(JSON.stringify([source.id, source.project])),
      sid: source.id, agent: source.agent_id, original, project }]
    this.changed()
  }

  close(link: Link) {
    const key = JSON.stringify([link.sid, link.agent, link.project])
    this.origins.delete(key)
    for (const [target, from] of this.origins) if (from === key) this.origins.delete(target)
    this.links = this.links.filter(item => item !== link)
    this.changed()
  }

  prune(sessions: AquaSession[]) {
    const active = this.links.filter(link => sessions.some(s => matches(link, s)))
    if (this.origins.size) {
      const present = new Set([...sessions.filter(s => s.state !== 'ended'), ...this.tabs(sessions, active)].map(identity))
      for (const [target, from] of this.origins) {
        if (!present.has(target) || !present.has(from)) this.origins.delete(target)
      }
    }
    if (active.length !== this.links.length) {
      this.links = active
      this.changed()
    }
  }

  inWorkspace(workspace: string, source?: AquaSession): WindowTab | undefined {
    if (!source) return
    const mirror = this.links.find(link => projectWs(link.project) === workspace && matches(link, source))
    return mirror ? { ...source, project: mirror.project, group: undefined, mirror } : undefined
  }

  tabs(sessions: AquaSession[], links = this.links): WindowTab[] {
    return links.flatMap(mirror => {
      const source = sessions.find(s => matches(mirror, s))
      return source ? [{ ...source, project: mirror.project, group: undefined, mirror }] : []
    })
  }

  remember(source: WindowTab, target: WindowTab) {
    const from = identity(source)
    const to = identity(target)
    if (from !== to) this.origins.set(to, from)
  }

  source(target: WindowTab, tabs: WindowTab[]) {
    const from = this.origins.get(identity(target))
    return from ? tabs.find(tab => identity(tab) === from) : undefined
  }
}

const seatOf = (tab: AquaSession) => JSON.stringify([tab.id, tab.agent_id])

function identity(tab: WindowTab) {
  return JSON.stringify([tab.id, tab.agent_id, tab.project])
}

function matches(link: Link, s: AquaSession) {
  return s.id === link.sid && s.agent_id === link.agent && s.project === link.original && s.state !== 'ended'
}
