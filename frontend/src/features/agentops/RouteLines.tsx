import { useLayoutEffect, useMemo, useState, type RefObject } from 'react'
import { t } from '../../i18n/scope/aqua'
import { angleAt, drawPairs, pathOf, pointAt, type Box, type Drawn } from './curves'
import { warmth, type Ball, type Pair } from './flow'

/** Room a label takes on its line: two full lines while a round is open, and about its own text at rest. */
const LABEL = { w: 176, h: 44 }
const LETTER = 7
const REST = { h: 26, sides: 20 }
const labelOf = ({ ball, types }: Pair) => ball ? LABEL
  : { w: types.length ? Math.min(LABEL.w, types.join(' · ').length * LETTER + REST.sides) : LABEL.w, h: REST.h }

/** Where each card stands on the canvas. Empty while nothing is laid out yet. */
export function useBoxes(root: RefObject<HTMLElement | null>, layout: unknown) {
  const [boxes, setBoxes] = useState(new Map<string, Box>())
  useLayoutEffect(() => {
    const canvas = root.current
    if (!canvas || typeof ResizeObserver === 'undefined') return
    const nodes = [...canvas.querySelectorAll<HTMLElement>('[data-direction]')]
    function measure() {
      const origin = canvas!.getBoundingClientRect()
      // A zoomed window scales the measured sizes, while the drawing uses the unscaled ones.
      const zoom = origin.width / canvas!.offsetWidth || 1
      const next = new Map<string, Box>()
      for (const node of nodes) {
        const rect = node.getBoundingClientRect()
        if (rect.width) next.set(node.dataset.direction!, {
          x: (rect.left - origin.left) / zoom, y: (rect.top - origin.top) / zoom, w: rect.width / zoom, h: rect.height / zoom,
        })
      }
      setBoxes(known => JSON.stringify([...known]) === JSON.stringify([...next]) ? known : next)
    }
    const observer = new ResizeObserver(measure)
    observer.observe(canvas)
    nodes.forEach(node => observer.observe(node))
    measure()
    return () => observer.disconnect()
  }, [root, layout])
  return boxes
}

export const useDrawn = (pairs: Pair[], boxes: Map<string, Box>) => useMemo(() => drawPairs(pairs, boxes, labelOf), [pairs, boxes])

const BALL_COLOR: Record<Ball['kind'], string> = {
  queue: 'var(--brand)', review: 'var(--brand)', changes: 'var(--status-amber)', transfer: 'var(--status-amber)', decision: 'var(--status-red)',
}
export const ballColor = (pair: Pair) => pair.ball && BALL_COLOR[pair.ball.kind]

/** «R1 · waiting for critic»: the round and whose turn it is. */
export function ballText({ kind, round, holder, more }: Ball, name: (hub: string) => string) {
  const who = holder ? name(holder) : ''
  const turn = kind === 'queue' ? t('in the queue of {name}', { name: who }) : kind === 'review' ? t('waiting for {name}', { name: who })
    : kind === 'changes' ? t('changes, with {name}', { name: who }) : kind === 'transfer' ? t('Transfer required') : t('Coordinator decision required')
  return [round && 'R' + round, turn, more > 0 && '+' + more].filter(Boolean).join(' · ')
}

/** Which way along the line the turn goes: 1 to `b`, -1 to `a`, 0 when it is with neither. */
export const ballWay = ({ a, b, ball }: Pair) => ball?.holder === b ? 1 : ball?.holder === a ? -1 : 0

function Chevron({ line, at, way, size }: { line: Drawn; at: number; way: 1 | -1; size: number }) {
  const { x, y } = pointAt(line.curve, at)
  return <path data-way={way} d={`M${-size / 2} ${-size} L${size / 2} 0 L${-size / 2} ${size}`} strokeDasharray="none"
    transform={`translate(${x} ${y}) rotate(${angleAt(line.curve, at) + (way < 0 ? 180 : 0)})`} />
}

/** One line per pair: a thin dotted one at rest, a bright moving one while a round is open, cooling down after it. */
export function RouteLines({ pairs, drawn, lit, now }: { pairs: Pair[]; drawn: Map<string, Drawn>; lit?: Set<string>; now: number }) {
  return <svg aria-hidden="true" className="pointer-events-none absolute inset-0 overflow-visible" width="100%" height="100%">
    {pairs.map(pair => {
      const line = drawn.get(pair.key)
      if (!line) return null
      const way = ballWay(pair)
      const warm = warmth(pair, now)
      const live = !!pair.ball
      const dim = lit && !lit.has(pair.key)
      const marks: [number, 1 | -1][] = way ? [[0.16, way], [0.3, way], [0.7, way], [0.84, way]]
        : pair.forward && pair.back ? [[0.14, -1], [0.28, -1], [0.72, 1], [0.86, 1]] : pair.forward ? [[0.16, 1], [0.3, 1], [0.7, 1], [0.84, 1]]
          : [[0.16, -1], [0.3, -1], [0.7, -1], [0.84, -1]]
      const d = pathOf(line.curve)
      return <g key={pair.key} data-pair={pair.key} data-heat={live ? 'live' : warm > 0 ? 'warm' : 'rest'} fill="none" strokeLinecap="round"
        stroke={ballColor(pair) ?? (warm > 0 ? `color-mix(in srgb, var(--brand) ${Math.round(warm * 100)}%, var(--text-tertiary))` : 'var(--text-tertiary)')}
        strokeWidth={live ? 2 : 1 + warm / 2} opacity={dim ? 0.15 : live ? 1 : 0.55 + warm * 0.4} className="transition-opacity duration-med">
        {live && <path d={d} strokeWidth="8" opacity="0.14" />}
        <path d={d} strokeDasharray={live || warm > 0 ? undefined : '2 6'} />
        {live && way !== 0 && <path d={d} className="ops-flow" strokeWidth="4" strokeDasharray="2 22" style={{ animationDirection: way < 0 ? 'reverse' : undefined }} />}
        {marks.map(([at, to]) => <Chevron key={at} line={line} at={at} way={to} size={live ? 5 : 4} />)}
      </g>
    })}
  </svg>
}
