import { useId, useLayoutEffect, useRef, useState } from 'react'
import type { GraphData } from './graphData'

type Route = GraphData['connections'][number]
type Point = { left: number; right: number; start: number; end: number; y: number }
export const laneHeight = 64

// Route lanes start below the existing tree. Use the gaps beside each card
// so arrows can run past descendants without covering their controls.
export function useRouteLines(lines: Route[], enabled: boolean, hubs: unknown[]) {
  const lanes = useRef<HTMLDivElement>(null)
  const [points, setPoints] = useState(new Map<string, Point>())
  useLayoutEffect(() => {
    const root = lanes.current
    const tree = root?.closest('section')?.querySelector('[data-hierarchy]')
    if (!enabled || !root || !tree || typeof ResizeObserver === 'undefined') return
    const nodes = tree.querySelectorAll<HTMLElement>('[data-direction]')
    function measure() {
      const origin = root!.getBoundingClientRect()
      const next = new Map<string, Point>()
      for (const node of nodes) {
        const rect = node.getBoundingClientRect()
        const subtree = node.closest('li')!.getBoundingClientRect()
        if (rect.width) next.set(node.dataset.direction!, {
          left: subtree.left - origin.left, right: subtree.right - origin.left,
          start: rect.left - origin.left, end: rect.right - origin.left,
          y: rect.top + rect.height / 2 - origin.top,
        })
      }
      setPoints(next)
    }
    const observer = new ResizeObserver(measure)
    observer.observe(tree)
    observer.observe(root)
    nodes.forEach(node => { observer.observe(node); observer.observe(node.closest('li')!) })
    measure()
    return () => observer.disconnect()
  }, [enabled, hubs])
  const paths = new Map<string, { d: string; used: boolean; left: number; top: number }>()
  if (enabled) for (const line of lines) {
    const a = points.get(line.from)
    const b = points.get(line.to)
    if (!a || !b) continue
    const top = (paths.size + 0.5) * laneHeight
    const x = a.left + 2
    const end = b.right - 2
    const left = (x + end) / 2
    paths.set(line.id, { d: `M${a.start} ${a.y} H${x} V${top} H${end} V${b.y} H${b.end}`,
      used: !!line.requests.length, left, top })
  }
  return { paths, lanes }
}

export function RouteLines({ paths }: Pick<ReturnType<typeof useRouteLines>, 'paths'>) {
  const marker = useId()
  return <svg aria-hidden="true" className="pointer-events-none absolute inset-0 overflow-visible text-brand"
    width="100%" height={paths.size * laneHeight}>
    <defs><marker id={marker} markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto">
      <path d="M0 0 L6 3 L0 6 Z" fill="currentColor" />
    </marker></defs>
    {[...paths].map(([id, { d, used }]) => <path key={id} d={d} fill="none" stroke="currentColor"
      strokeWidth="1.5" strokeDasharray={used ? undefined : '5 4'} markerEnd={`url(#${marker})`} />)}
  </svg>
}
