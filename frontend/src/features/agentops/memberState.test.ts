import { expect, it } from 'vitest'
import { currentJob, memberPulse, teamPulse, underReview } from './memberState'
import type { Job, Member, ProjectView, TeamView } from './view'

const job = (id: string, status = 'started', startedAt?: string): Job => ({ id, version: 1, goal: id, status, startedAt })
const member = (id: string, more: Partial<Member> = {}): Member => ({ id, name: id, ...more })
const view = (...requests: object[]) => ({ graph: { requests } }) as unknown as ProjectView
const alone = (m: Member, v = view()) => memberPulse(m, 'hub', underReview(v))

it.each([
  ['blocked', { overview: { terminal: { value: 'question', source: 'cli' } }, jobs: [job('a')] }],
  ['blocked', { overview: { error: { value: 'delivery_failed', source: 'server' } } }],
  ['waiting', { waits: [{}], jobs: [job('a')] }],
  ['quiet', { overview: { quiet_s: { value: 2700, source: 'timer' } }, jobs: [job('a')] }],
  ['reviewing', { overview: { reviews: [{ value: 'started', source: 'agent', request_id: 'r', round: 1, revision: null }] } }],
  ['working', { jobs: [job('a')] }],
  ['working', { overview: { terminal: { value: 'no_known_stall', source: 'cli' } }, jobs: [job('a')] }],
  ['assigned', { jobs: [job('a', 'accepted')] }],
  ['idle', {}],
] as [string, Partial<Member>][])('reads %s', (pulse, more) => expect(alone(member('x', more))).toBe(pulse))

it('puts only the author of a pool in review, not the others of its place', () => {
  const one = member('one', { jobs: [job('a')] }), two = member('two', { jobs: [job('b')] })
  const team = { hubs: [{ id: 'hub', members: [one, two], failures: [] }] } as unknown as TeamView
  for (const request of [{ assignment: 'a', author: 'operator' }, { assignment: '', author: 'one' }])
    expect([...teamPulse(team, view({ from: 'hub', status: 'assigned', ...request }))]).toEqual([['one', 'review'], ['two', 'working']])
  expect(alone(one, view({ from: 'hub', status: 'completed', assignment: 'a' }))).toBe('working')
})

it('takes the newest assignment of a pool, whoever has it', () => {
  const early = job('early', 'started', '2030-01-01T09:00:00Z'), late = job('late', 'started', '2030-01-01T10:00:00Z')
  expect(currentJob([member('one', { jobs: [job('old'), late] }), member('two', { jobs: [early] })])).toEqual({ job: late, more: 2 })
  expect(currentJob([])).toEqual({ job: undefined, more: 0 })
})
