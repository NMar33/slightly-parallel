import { expect, it } from 'vitest'
import { drawPairs, pointAt, type Box } from './curves'
import { arrange, islandsOf, lit, pairsOf, TIERS, warmth } from './flow'
import type { ReviewRequest, Route } from './graphData'
import type { HubView, Member, TeamView } from './view'

const hub = (id: string, purpose: string, folder?: string, kind: Member['workspaceKind'] = 'worktree'): HubView => ({
  id, name: id, purpose, inbound: [], failures: [],
  members: folder ? [{ id: 'cc-' + id, name: id, workspace: folder, workspaceKind: kind }] : [],
})
const team = (...hubs: HubView[]) => ({ hubs } as unknown as TeamView)
const four = team(hub('lead', 'coordinate', '/main', 'project'), hub('back', 'work', '/w/back'), hub('front', 'work', '/w/front'),
  hub('critic', 'review', '/main', 'project'))
const request = (id: string, from: string, to: string, more: Partial<ReviewRequest> = {}) =>
  ({ id, from, to, status: 'completed', reason: 'pass', work: 'w', round: 1, attempts: [], ...more }) as unknown as ReviewRequest
const route = (id: string, from: string, to: string, requests: ReviewRequest[] = [], purpose = 'Review') =>
  ({ id, from, to, requests, rules: { purpose }, enabled: true }) as unknown as Route
const pairs = (routes: Route[], open = ['w']) => pairsOf(four, routes, routes.flatMap(r => r.requests), new Set(open))

it('makes one pair of any number of routes between two places, and loses none', () => {
  const routes = [route('1', 'critic', 'back'), route('2', 'back', 'critic', [], 'Consult'), route('3', 'back', 'critic'), route('4', 'lead', 'back')]
  const found = pairs(routes)
  expect(found.map(p => [p.a, p.b, p.forward, p.back, p.types])).toEqual([
    ['back', 'critic', true, true, ['Review', 'Consult']], ['lead', 'back', true, false, ['Review']]])
  expect(found.flatMap(p => p.routes)).toHaveLength(routes.length)
})

it('leaves out what has no two cards to stand between', () => {
  expect(pairs([route('1', 'back', 'elsewhere'), route('2', 'back', 'back')])).toEqual([])
})

it.each([
  ['the reviewer while a round is open', { status: 'assigned' }, 'critic', 'review'],
  ['the reviewer while it is in the queue', { status: 'queued' }, 'critic', 'queue'],
  ['the author after a request for changes', { reason: 'changes' }, 'back', 'changes'],
])('gives the turn to %s', (_, more, holder, kind) => {
  expect(pairs([route('1', 'back', 'critic', [request('r', 'back', 'critic', more)])])[0]!.ball).toMatchObject({ holder, kind, round: 1, more: 0 })
})

it('gives the turn to nobody once the review passed or the work is over', () => {
  const changes = request('r1', 'back', 'critic', { reason: 'changes' })
  expect(pairs([route('1', 'back', 'critic', [changes, request('r2', 'back', 'critic')])])[0]!.ball).toBeUndefined()
  expect(pairs([route('1', 'back', 'critic', [changes])], [])[0]!.ball).toBeUndefined()
})

it.each([
  ['findings on one work, though another passed', [{ work: 'w', reason: 'changes' }, { work: 'v' }], 'changes', 'back', 0],
  ['findings before a review that goes on', [{ work: 'w', reason: 'changes' }, { work: 'v', status: 'assigned' }], 'changes', 'back', 1],
  ['a decision before a queue', [{ work: 'w', status: 'escalated', rules: { escalation: 'lead' } }, { work: 'v', status: 'queued' }], 'decision', 'lead', 1],
])('keeps the works of one pair apart: %s', (_, requests, kind, holder, more) => {
  const all = requests.map((r, i) => request('r' + i, 'back', 'critic', r as never))
  expect(pairs([route('1', 'back', 'critic', all)], ['w', 'v'])[0]!.ball).toMatchObject({ kind, holder, more })
})

it('cools a line down over half an hour after its last round', () => {
  const at = Date.parse('2030-01-01T10:00:00Z')
  const [pair] = pairs([route('1', 'back', 'critic', [request('r', 'back', 'critic',
    { attempts: [{ assignedAt: '2030-01-01T09:00:00Z', closedAt: '2030-01-01T10:00:00Z' }] as never })])])
  expect([0, 15, 30, 600].map(minutes => warmth(pair!, at + minutes * 60_000))).toEqual([1, 0.5, 0, 0])
  expect(warmth(pairs([route('1', 'back', 'critic')])[0]!, at)).toBe(0)
})

it('puts the places of one folder on one island, and never by a path alone', () => {
  const islands = islandsOf(four)
  expect(islands.map(i => [i.hubs.map(h => h.id), i.agents, !!i.place])).toEqual([
    [['lead', 'critic'], 2, true], [['back'], 1, true], [['front'], 1, true]])
  const guessed = team(hub('a', 'work', '/same', undefined), hub('b', 'work', '/same', undefined))
  for (const h of guessed.hubs) h.members[0]!.workspaceKind = undefined
  expect(islandsOf(guessed).map(i => i.place)).toEqual([undefined, undefined])
})

it('stands the shared folder in the middle, across its rows, with the work on both sides', () => {
  expect(arrange(islandsOf(four), TIERS).map(i => [i.key, i.column, i.from, i.to])).toEqual([
    ['folder:/w/back', 0, 1, 1], ['folder:/main', 1, 0, 2], ['folder:/w/front', 2, 1, 1]])
})

it('never lets two islands of a column meet', () => {
  const many = team(hub('lead', 'coordinate', '/l'), ...Array.from({ length: 5 }, (_, i) => hub('w' + i, 'work', '/w' + i)),
    hub('c1', 'review', '/c1'), hub('c2', 'review', '/c2'), hub('none', 'work'))
  const placed = arrange(islandsOf(many), TIERS)
  expect(placed.flatMap(i => i.hubs)).toHaveLength(many.hubs.length)
  for (const one of placed) for (const two of placed)
    if (one !== two && one.column === two.column) expect(one.to < two.from || two.to < one.from).toBe(true)
})

const boxes = new Map<string, Box>([['lead', { x: 300, y: 0, w: 200, h: 100 }], ['back', { x: 0, y: 200, w: 200, h: 100 }],
  ['front', { x: 300, y: 200, w: 200, h: 100 }], ['critic', { x: 300, y: 400, w: 200, h: 100 }]])
const label = { w: 120, h: 40 }

it('draws a line from its first place to its second, past a card between them', () => {
  const [pair] = pairs([route('1', 'critic', 'lead')])
  const { curve } = drawPairs([pair!], boxes, () => label).get(pair!.key)!
  expect(pair!.a).toBe('lead')
  expect(curve[0].y).toBeLessThan(curve[3].y)
  const between = boxes.get('front')!
  for (let t = 0; t <= 1; t += 0.02) {
    const p = pointAt(curve, t)
    expect(p.x > between.x && p.x < between.x + between.w && p.y > between.y && p.y < between.y + between.h).toBe(false)
  }
})

const meets = (a: Box, b: Box) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h
/** The sizes of the page: cards of 232 by 98, rows 120 apart, labels of 176 by 44. */
const real = { w: 176, h: 44 }
it.each([32, 82])('keeps the labels off the cards and off each other, with %i px between two cards of a row', gap => {
  const card = (x: number, row: number): Box => ({ x, y: row * 218, w: 232, h: 98 })
  const laid = new Map([['lead', card(232 + gap, 0)], ['back', card(0, 1)], ['front', card(232 + gap, 1)], ['critic', card(232 + gap, 2)]])
  const found = pairs([route('1', 'back', 'front'), route('2', 'lead', 'back'), route('3', 'front', 'critic')])
  const labels = [...drawPairs(found, laid, () => real).values()].map(d => ({ x: d.label.x - real.w / 2, y: d.label.y - real.h / 2, ...real }))
  expect(labels).toHaveLength(3)
  labels.forEach((one, i) => [...laid.values(), ...labels.slice(i + 1)].forEach(two => expect(meets(one, two)).toBe(false)))
})

it('brings three cards of a row to one below them, apart at its edge and past each other', () => {
  const at = (x: number, y: number): Box => ({ x, y, w: 232, h: 98 })
  const row = team(hub('w0', 'work'), hub('w1', 'work'), hub('w2', 'work'), hub('r', 'review'))
  const laid = new Map([['w0', at(160, 48)], ['w1', at(424, 48)], ['w2', at(688, 48)], ['r', at(424, 268)]])
  const found = pairsOf(row, ['w0', 'w1', 'w2'].map(id => route(id, id, 'r')), [], new Set())
  const drawn = found.map(p => ({ ...drawPairs(found, laid, () => real).get(p.key)!, pair: p }))
  for (const { curve, pair } of drawn) for (const [id, box] of laid) {
    if (id === pair.a || id === pair.b) continue
    for (let t = 0; t <= 1; t += 0.01) expect(meets({ ...pointAt(curve, t), w: 0, h: 0 }, box)).toBe(false)
  }
  const ends = drawn.map(d => d.curve[3])
  ends.forEach((one, i) => ends.slice(i + 1).forEach(two => expect(Math.hypot(one.x - two.x, one.y - two.y)).toBeGreaterThan(16)))
  const labels = drawn.map(d => ({ x: d.label.x - real.w / 2, y: d.label.y - real.h / 2, ...real }))
  labels.forEach((one, i) => [...laid.values(), ...labels.slice(i + 1)].forEach(two => expect(meets(one, two)).toBe(false)))
})

it('finds a place for every label between three cards and two, all connected', () => {
  const at = (x: number, y: number): Box => ({ x, y, w: 232, h: 98 })
  const dense = team(hub('w0', 'work'), hub('w1', 'work'), hub('w2', 'work'), hub('r0', 'review'), hub('r1', 'review'))
  const laid = new Map([['w0', at(160, 48)], ['w1', at(424, 48)], ['w2', at(688, 48)], ['r0', at(292, 266)], ['r1', at(556, 266)]])
  const routes = ['r0', 'r1'].flatMap(r => ['w0', 'w1', 'w2'].map(w => route(w + r, w, r)))
  const found = pairsOf(dense, routes, [], new Set())
  const drawn = [...drawPairs(found, laid, () => real).values()]
  expect(drawn).toHaveLength(6)
  const labels = drawn.map(d => ({ x: d.label.x - real.w / 2, y: d.label.y - real.h / 2, ...real }))
  labels.forEach((one, i) => [...laid.values(), ...labels.slice(i + 1)].forEach(two => expect(meets(one, two)).toBe(false)))
  // Each stays by its own line.
  drawn.forEach(({ curve, label: { x, y } }) => expect(Math.min(...Array.from({ length: 51 }, (_, i) => {
    const p = pointAt(curve, i / 50)
    return Math.max(Math.abs(p.x - x) - real.w / 2, Math.abs(p.y - y) - real.h / 2)
  }))).toBeLessThanOrEqual(0))
})

it('keeps every label where the page can scroll to, with four cards and four all connected', () => {
  const ids = [0, 1, 2, 3]
  const full = team(...ids.map(i => hub('w' + i, 'work')), ...ids.map(i => hub('r' + i, 'review')))
  const laid = new Map(['w', 'r'].flatMap((row, y) => ids.map((i): [string, Box] => [row + i, { x: 160 + 264 * i, y: [48, 266][y]!, w: 232, h: 98 }])))
  const found = pairsOf(full, ids.flatMap(r => ids.map(w => route(`${w}-${r}`, 'w' + w, 'r' + r))), [], new Set())
  const labels = [...drawPairs(found, laid, () => real).values()].map(d => ({ x: d.label.x - real.w / 2, y: d.label.y - real.h / 2, ...real }))
  expect(labels).toHaveLength(16)
  labels.forEach((one, i) => {
    expect(one.x).toBeGreaterThanOrEqual(0)
    expect(one.y).toBeGreaterThanOrEqual(0)
    for (const two of [...laid.values(), ...labels.slice(i + 1)]) expect(meets(one, two)).toBe(false)
  })
})

it('keeps a label off the folder name over a card while the line has another spot', () => {
  const laid = new Map<string, Box>([['front', { x: 0, y: 0, w: 232, h: 98 }], ['critic', { x: 0, y: 186, w: 232, h: 98 }]])
  const [pair] = pairs([route('1', 'front', 'critic')])
  const { label: { y } } = drawPairs([pair!], laid, () => ({ w: 80, h: 44 })).get(pair!.key)!
  expect(y - 22).toBeGreaterThanOrEqual(98)
  expect(y + 22).toBeLessThanOrEqual(186 - 28)
})

it('lights a place with everyone it exchanges work with', () => {
  const found = pairs([route('1', 'lead', 'back'), route('2', 'front', 'critic')])
  expect(lit(undefined, found)).toBeUndefined()
  expect([...lit({ hubs: ['back'] }, found)!.hubs].sort()).toEqual(['back', 'lead'])
  expect([...lit({ pair: found[1]!.key }, found)!.hubs].sort()).toEqual(['critic', 'front'])
})
