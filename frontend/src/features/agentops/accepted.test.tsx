import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import type { LaunchItem } from './commands'
import { ItemResult } from './LaunchResults'
import { MemberFacts } from './MemberFacts'
import { projectView } from './snapshot'

afterEach(cleanup)

const RECEIPT = /Receipt of the assignment is not/
const DELIVERED = /delivered, not accepted yet/
const TOOLS = /Check access to SP tools/
const item = (more: Partial<LaunchItem>) => <ItemResult item={{ key: 'v', name: 'Vega', stage: 'ready', start: 'go', parameters: {}, ...more }} />

it.each([
  ['sent', RECEIPT, DELIVERED], ['delivered', DELIVERED, RECEIPT],
])('does not let ready pass for an accepted assignment while it is %s', (assignment, shown, other) => {
  render(item({ assignment, untaken: true }))
  expect(screen.getByRole('status')).toHaveTextContent(shown)
  expect(screen.queryByText(other)).toBeNull()
})

it.each([
  ['no assignment was given', {}],
  ['the agent accepted it', { assignment: 'accepted' }],
  ['the agent started', { assignment: 'started' }],
  ['the delivery already failed', { assignment: 'sent', untaken: true, delivery_status: 'failed' }],
  ['the launch is not ready', { assignment: 'sent', untaken: true, stage: 'identity' }],
])('says nothing about the receipt when %s', (_, more) => {
  render(item(more))
  expect(screen.queryByRole('status')).toBeNull()
})

const seat = fixture.objects.find(o => o.type === 'Participation')!
const work = fixture.objects.find(o => o.type === 'Work')!
function table(status: string, quiet: boolean) {
  const at = '2030-01-01T10:00:00Z'
  const overview = { last_event: { value: 'turn', source: 'cli', at }, ...(quiet && { quiet_s: { value: 2700, source: 'timer', at } }) }
  const objects = [...fixture.objects.filter(o => o.type !== 'Assignment').map(o => o.id === seat.id ? { ...o, overview } : o),
    { type: 'Assignment', id: 'a', version: 1, work_id: work.id, participation_id: seat.id, status, untaken: status === 'sent', start: 'go' }]
  const members = projectView({ ...fixture, objects } as never).teams[0]!.hubs.flatMap(h => h.members)
  render(<MemberFacts member={members.find(m => m.seat?.id === seat.id)!} />)
}

it('mentions an assignment only when there is one', () => {
  render(item({}))
  expect(screen.queryByText(/Assignment/)).toBeNull()
  cleanup()
  render(item({ assignment_id: 'a', assignment: 'accepted' }))
  expect(screen.getByText(/Assignment · accepted/)).toBeInTheDocument()
})

it('advises to check the tools only of a silent agent that has not accepted', () => {
  table('sent', true)
  expect(screen.getByText(TOOLS)).toBeVisible()
  for (const [status, quiet] of [['sent', false], ['accepted', true]] as const) {
    cleanup()
    table(status, quiet)
    expect(screen.queryByText(TOOLS)).toBeNull()
  }
})
