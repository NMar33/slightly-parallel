import type { Pair } from './flow'

export interface Point { x: number; y: number }
export interface Box extends Point { w: number; h: number }
/** A cubic Bézier: start, two controls, end. */
export type Curve = [Point, Point, Point, Point]

export function pointAt([p0, p1, p2, p3]: Curve, t: number): Point {
  const u = 1 - t
  const mix = (k: 'x' | 'y') => u ** 3 * p0[k] + 3 * u * u * t * p1[k] + 3 * u * t * t * p2[k] + t ** 3 * p3[k]
  return { x: mix('x'), y: mix('y') }
}

/** The direction of the curve at `t`, in degrees. */
export function angleAt([p0, p1, p2, p3]: Curve, t: number) {
  const u = 1 - t
  const slope = (k: 'x' | 'y') => 3 * u * u * (p1[k] - p0[k]) + 6 * u * t * (p2[k] - p1[k]) + 3 * t * t * (p3[k] - p2[k])
  return Math.atan2(slope('y'), slope('x')) * 180 / Math.PI
}

export const pathOf = ([p0, p1, p2, p3]: Curve) =>
  `M${p0.x} ${p0.y} C${p1.x} ${p1.y} ${p2.x} ${p2.y} ${p3.x} ${p3.y}`

const SAMPLES = 32
/** Height over a card that the name of its folder takes. */
const BADGE = 28
/** Room kept between a line and a card it passes. */
const CLEARANCE = 8
const BULGES = [70, 140, 240, 360, 520]
/** Where on a line its label may stand, the best first. */
const SPOTS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10].flatMap(i => i ? [0.5 - i * 0.04, 0.5 + i * 0.04] : [0.5])
/** How far labels may push each other along their lines, and how much looking that is worth. */
const PUSHES = 3
const LOOKS = 4000
/** Steps away from a line for a label that fits nowhere on it, the nearest first. */
const STEP = 12
const ASIDE = Array.from({ length: 61 * 61 }, (_, i) => ({ x: (i % 61 - 30) * STEP, y: (Math.floor(i / 61) - 30) * STEP }))
  .sort((a, b) => Math.hypot(a.x, a.y) - Math.hypot(b.x, b.y))

const inside = (p: Point, box: Box, pad: number) =>
  p.x > box.x - pad && p.x < box.x + box.w + pad && p.y > box.y - pad && p.y < box.y + box.h + pad

/** The canvas scrolls down and to the right only. What starts above or left of it cannot be reached. */
const reachable = (box: Box) => box.x >= 0 && box.y >= 0

const overlap = (a: Box, b: Box) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h

function hits(curve: Curve, obstacles: Box[]) {
  let count = 0
  for (let i = 1; i < SAMPLES; i++) {
    const p = pointAt(curve, i / SAMPLES)
    if (obstacles.some(box => inside(p, box, CLEARANCE))) count++
  }
  return count
}

const midX = (box: Box) => box.x + box.w / 2
const midY = (box: Box) => box.y + box.h / 2
const sameRow = (a: Box, b: Box) => a.y < b.y + b.h && b.y < a.y + a.h

/** Ways from the upper or left card to the other one, the plainest first. `out` and `into` shift the two ends along
 *  the card's edge, so lines that share a side never share a point. */
function ways(first: Box, second: Box, out: number, into: number): Curve[] {
  const y1 = midY(first) + out * first.h / first.w, y2 = midY(second) + into * second.h / second.w
  const aside = BULGES.flatMap(bulge => {
    const right = Math.max(first.x + first.w, second.x + second.w) + bulge
    const left = Math.min(first.x, second.x) - bulge
    return ([[right, first.w, second.w], [left, 0, 0]] as const).map(([x, w1, w2]): Curve => [
      { x: first.x + w1, y: y1 }, { x, y: y1 }, { x, y: y2 }, { x: second.x + w2, y: y2 }])
  })
  if (sameRow(first, second)) {
    const from = { x: first.x + first.w, y: midY(first) }, to = { x: second.x, y: midY(second) }
    const pull = (to.x - from.x) / 2
    const under = BULGES.map((bulge): Curve => {
      const y = Math.max(first.y + first.h, second.y + second.h)
      return [{ x: midX(first) + out, y: first.y + first.h }, { x: midX(first) + out, y: y + bulge },
        { x: midX(second) + into, y: y + bulge }, { x: midX(second) + into, y: second.y + second.h }]
    })
    return [[from, { x: from.x + pull, y: from.y }, { x: to.x - pull, y: to.y }, to], ...under]
  }
  const from = { x: midX(first) + out, y: first.y + first.h }, to = { x: midX(second) + into, y: second.y }
  const pull = Math.max(24, (to.y - from.y) / 2)
  return [[from, { x: from.x, y: from.y + pull }, { x: to.x, y: to.y - pull }, to], ...aside]
}

/** The ends on one edge of a card stand apart, in the order of where they lead. */
function spread(pairs: Pair[], boxes: Map<string, Box>) {
  const edges = new Map<string, { hub: string; key: string; x: number }[]>()
  for (const { key, a, b } of pairs) {
    const one = boxes.get(a), two = boxes.get(b)
    if (!one || !two) continue
    // Between two cards of a row a line may go under both, so it has its place on both lower edges.
    const level = sameRow(one, two)
    for (const [hub, own, other] of [[a, one, two], [b, two, one]] as const) {
      const edge = JSON.stringify([hub, level || own.y < other.y])
      edges.set(edge, [...edges.get(edge) ?? [], { hub, key, x: midX(other) }])
    }
  }
  const shifts = new Map<string, number>()
  for (const ends of edges.values()) {
    const step = Math.min(36, boxes.get(ends[0]!.hub)!.w * 0.7 / ends.length)
    ends.sort((l, r) => l.x - r.x).forEach(({ hub, key }, i) =>
      shifts.set(JSON.stringify([hub, key]), (i - (ends.length - 1) / 2) * step))
  }
  return (hub: string, key: string) => shifts.get(JSON.stringify([hub, key])) ?? 0
}

/** Finds each label a spot of its own. One that finds none asks those in its way to move along their lines. */
function seating() {
  const seats = new Map<string, Box>()
  const spots = new Map<string, Box[]>()
  let looks = 0
  function seat(key: string, moves: number): boolean {
    if (looks++ > LOOKS) return false
    const choices = spots.get(key)!.map(box => ({ box, rivals: [...seats].filter(([other, taken]) => other !== key && overlap(box, taken)) }))
    const free = choices.find(({ rivals }) => !rivals.length)
    if (free) { seats.set(key, free.box); return true }
    if (!moves) return false
    const before = new Map(seats)
    for (const { box, rivals } of choices) {
      rivals.forEach(([other]) => seats.delete(other))
      seats.set(key, box)
      if (rivals.every(([other]) => seat(other, moves - 1))) return true
      seats.clear()
      before.forEach((taken, other) => seats.set(other, taken))
    }
    return false
  }
  // A label off its line stays where it was put, and the others keep clear of it.
  const pin = (key: string, box: Box) => { spots.set(key, [box]); seats.set(key, box) }
  return { seats, pin, seat: (key: string, boxes: Box[]) => { spots.set(key, boxes); looks = 0; return seat(key, PUSHES) } }
}

export interface Drawn { curve: Curve; label: Point }

/** One line per pair, from `a` to `b`, past the cards between them, and a free spot on it for the label. */
export function drawPairs(pairs: Pair[], boxes: Map<string, Box>, labelOf: (pair: Pair) => { w: number; h: number }): Map<string, Drawn> {
  const shift = spread(pairs, boxes)
  const curves = new Map<string, Curve>()
  const labels = seating()
  const cards = [...boxes.values()]
  const badges = cards.map(card => ({ ...card, y: card.y - BADGE, h: BADGE }))
  for (const pair of pairs) {
    const { key, a, b } = pair
    const label = labelOf(pair)
    const around = ({ x, y }: Point): Box => ({ x: x - label.w / 2, y: y - label.h / 2, ...label })
    const one = boxes.get(a), two = boxes.get(b)
    if (!one || !two) continue
    const turned = sameRow(one, two) ? one.x > two.x : one.y > two.y
    const [first, second, from, to] = turned ? [two, one, b, a] : [one, two, a, b]
    const others = [...boxes].filter(([id]) => id !== a && id !== b).map(([, box]) => box)
    const ranked = ways(first, second, shift(from, key), shift(to, key)).map((curve, i) => ({
      curve, i, hits: hits(curve, others), spots: SPOTS.map(t => around(pointAt(curve, t))).filter(box => reachable(box) && !cards.some(card => overlap(box, card)))
        // The name of the folder stands right over a card. A label goes there only when there is no other spot.
        .sort((l, r) => Number(badges.some(badge => overlap(l, badge))) - Number(badges.some(badge => overlap(r, badge)))),
    }))
      // A label on a card hides more of it than a line that touches its corner.
      .sort((l, r) => (l.hits + (l.spots.length ? 0 : SAMPLES)) - (r.hits + (r.spots.length ? 0 : SAMPLES)) || l.i - r.i)
    // A longer way round is taken for the label's sake only where it crosses no card.
    const chosen = ranked.find((way, i) => (!i || !way.hits) && labels.seat(key, way.spots)) ?? ranked[0]!
    if (!labels.seats.has(key)) {
      const middle = around(pointAt(chosen.curve, 0.5))
      const taken = [...cards, ...labels.seats.values()]
      const near = ASIDE.map(({ x, y }) => ({ ...middle, x: middle.x + x, y: middle.y + y }))
      labels.pin(key, near.find(box => reachable(box) && !taken.some(other => overlap(box, other)))
        ?? { ...middle, x: Math.max(0, middle.x), y: Math.max(0, middle.y) })
    }
    curves.set(key, turned ? [...chosen.curve].reverse() as Curve : chosen.curve)
  }
  return new Map([...curves].map(([key, curve]) => {
    const box = labels.seats.get(key)!
    return [key, { curve, label: { x: midX(box), y: midY(box) } }]
  }))
}
