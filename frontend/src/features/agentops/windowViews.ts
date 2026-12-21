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

/** Window-local links point at real sessions. Never substitute a view ID in a terminal command. */
export class WindowViews {
  links: readonly Link[] = []
  private origins = new Map<string, string>()
  private counts = new Map<string, number>()
  private mounted = new Map<string, string>()

  constructor(private update: () => void) {}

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
    this.update()
  }

  close(link: Link) {
    const key = JSON.stringify([link.sid, link.agent, link.project])
    this.origins.delete(key)
    for (const [target, from] of this.origins) if (from === key) this.origins.delete(target)
    this.links = this.links.filter(item => item !== link)
    this.update()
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
      this.update()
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

function identity(tab: WindowTab) {
  return JSON.stringify([tab.id, tab.agent_id, tab.project])
}

function matches(link: Link, s: AquaSession) {
  return s.id === link.sid && s.agent_id === link.agent && s.project === link.original && s.state !== 'ended'
}
