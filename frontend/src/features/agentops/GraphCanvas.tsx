import { useEffect, useMemo, useRef, useState } from 'react'
import { t } from '../../i18n/scope/aqua'
import { MINUTE_MS } from '../../utils/dateUtils'
import { ballColor, ballText, ballWay, RouteLines, useBoxes, useDrawn } from './RouteLines'
import { angleAt } from './curves'
import { basename, placeLabel, shortKind, shortRef } from './Display'
import { arrange, islandsOf, lit, tierOf, TIERS, warmth, type Focus, type Light, type Pair, type Placed, type Tier } from './flow'
import { TeamNode, type Open } from './TeamNode'
import type { Reviewed } from './memberState'
import type { HubView, ProjectView, TeamView } from './view'

const tierName = (tier: Tier) => ({ coordinate: t('Coordination'), work: t('Work'), review: t('Checks') })[tier]

/** «[worktree] orion-backend · branch · 5358b90»: the ground under the cards. The full path is in the tooltip. */
function Ground({ island }: { island: Placed }) {
  const { place, agents } = island
  if (!place?.workspace) return null
  const { head } = place.overview ?? {}
  const ref = head?.ref ?? place.branch
  return <span title={[placeLabel(place.workspaceKind, agents), place.workspace, ref, head?.value].filter(Boolean).join(' · ')}
    className="absolute -top-10 left-12 max-w-[calc(100%-24px)] h-20 px-6 flex items-center gap-4 text-11 text-secondary bg-base rounded-input">
    <span className="shrink-0 text-tertiary">[{shortKind(place.workspaceKind, agents)}]</span>
    <span className="truncate shrink-0 max-w-[50%] font-medium">{basename(place.workspace)}</span>
    {ref && <span className="truncate">{shortRef(ref)}</span>}
    {head?.value && <code className="shrink-0 text-tertiary">{head.value.slice(0, 7)}</code>}
  </span>
}

/** Renews the time while a finished round still cools down on its line. */
function useCooling(pairs: Pair[]) {
  const [now, tick] = useState(() => Date.now())
  const cooling = pairs.some(pair => warmth(pair, now) > 0)
  useEffect(() => {
    if (!cooling) return
    const timer = setInterval(() => tick(Date.now()), MINUTE_MS)
    return () => clearInterval(timer)
  }, [cooling])
  useEffect(() => tick(Date.now()), [pairs])
  return now
}

export interface CanvasProps {
  team: TeamView; view: ProjectView; pairs: Pair[]; reviewed: Reviewed; open: Open; link: boolean
  focus?: Focus; light: Light
  chosen?: Focus; select: (focus: Focus) => void
  connect: (from: string, to: string) => void
}

/** Places in rows by what they do, on the folders they work in, with one line for each two that exchange work. */
export function GraphCanvas({ team, view, pairs, reviewed, open, link, focus, light, chosen, select, connect }: CanvasProps) {
  const root = useRef<HTMLDivElement>(null)
  const islands = useMemo(() => {
    const tiers = TIERS.filter(tier => team.hubs.some(hub => tierOf(hub) === tier))
    return { tiers, placed: arrange(islandsOf(team), tiers) }
  }, [team])
  const boxes = useBoxes(root, team)
  const drawn = useDrawn(pairs, boxes)
  useEffect(() => {
    // A graph wider than the page opens on its middle, where the coordinator is.
    const frame = root.current?.parentElement
    if (frame) frame.scrollLeft = (frame.scrollWidth - frame.clientWidth) / 2
  }, [team.id])
  const bright = lit(focus, pairs)
  // A line between two places of the last row goes under them.
  const last = new Set(team.hubs.filter(hub => tierOf(hub) === islands.tiers.at(-1)).map(hub => hub.id))
  const under = pairs.some(pair => last.has(pair.a) && last.has(pair.b))
  const now = useCooling(pairs)
  const names = new Map(team.hubs.map(h => [h.id, h.name]))
  const name = (id: string) => names.get(id) ?? t('Unknown')
  const node = (hub: HubView) => <TeamNode key={hub.id} {...{ hub, team, view, reviewed, open, link }}
    chosen={!!chosen && 'hubs' in chosen && chosen.hubs.includes(hub.id)} dim={!!bright && !bright.hubs.has(hub.id)}
    select={() => select({ hubs: [hub.id] })} light={light({ hubs: [hub.id] })} accept={from => connect(from, hub.id)} />
  return <div className="overflow-x-auto">
    <div ref={root} data-hierarchy className={'relative w-max mx-auto px-32 pt-32 grid gap-x-48 gap-y-[88px] ' + (under ? 'pb-96' : 'pb-32')}
      style={{ gridTemplateRows: `repeat(${islands.tiers.length}, auto)` }}>
      {islands.tiers.map((tier, row) => <span key={tier} style={{ gridColumn: 1, gridRow: row + 1 }}
        className="self-center text-11 text-tertiary">{tierName(tier)}</span>)}
      {islands.placed.map(island => <div key={island.key} data-island={island.place ? island.agents > 1 ? 'shared' : 'own' : 'none'}
        className={'relative grid px-16 py-16 rounded-modal ' + (!island.place ? '' : 'border ' + (island.agents > 1
          ? 'border-border-strong bg-[color-mix(in_srgb,var(--status-info)_5%,transparent)]' : 'border-dashed border-border-strong'))}
        style={{ gridColumn: island.column + 2, gridRow: `${island.from + 1} / ${island.to + 2}`, gridTemplateRows: 'subgrid' }}>
        <Ground island={island} />
        {islands.tiers.slice(island.from, island.to + 1).map((tier, i) => <div key={tier} style={{ gridRow: i + 1 }}
          className="flex items-center justify-center gap-32">{island.hubs.filter(hub => tierOf(hub) === tier).map(node)}</div>)}
      </div>)}
      <RouteLines pairs={pairs} drawn={drawn} lit={bright?.pairs} now={now} />
      {pairs.map(pair => {
        const line = drawn.get(pair.key)
        const way = ballWay(pair)
        const arrow = pair.forward && pair.back ? '↔' : pair.forward ? '→' : '←'
        const types = pair.types.join(' · ') || t('Connection type unavailable')
        const ball = pair.ball && ballText(pair.ball, name)
        const dim = !!bright && !bright.pairs.has(pair.key)
        const turn = line && way ? angleAt(line.curve, 0.5) + (way < 0 ? 180 : 0) : 0
        return <button key={pair.key} type="button" data-route={pair.key}
          aria-label={[`${name(pair.a)} ${arrow} ${name(pair.b)}`, types, ball].filter(Boolean).join(' · ')}
          aria-expanded={!!chosen && 'pair' in chosen && chosen.pair === pair.key}
          className={'z-sticky max-w-[176px] flex flex-col items-center rounded-input border bg-base px-8 py-2 text-11 transition-opacity duration-med '
            + (line ? 'absolute -translate-x-1/2 -translate-y-1/2 ' : 'relative ') + (dim ? 'opacity-20' : '')}
          style={{ borderColor: ballColor(pair) ?? 'var(--border-default)', ...(line && { left: line.label.x, top: line.label.y }) }}
          onClick={() => select({ pair: pair.key })}
          {...light({ pair: pair.key })}>
          <span className="max-w-full truncate text-secondary">{types}</span>
          {ball && <span className="max-w-full flex items-center gap-4 font-medium">
            <span className="truncate">{ball}</span>
            {way !== 0 && <span aria-hidden="true" className="shrink-0" style={{ color: ballColor(pair), transform: `rotate(${turn}deg)` }}>»</span>}
          </span>}
        </button>
      })}
    </div>
  </div>
}
