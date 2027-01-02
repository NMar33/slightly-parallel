import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Observations } from './Observations'
import { projectView } from './snapshot'
import { seenHelpers } from './helperRecords'
import type { Values } from './view'

afterEach(cleanup)
const job = fixture.objects.find(o => o.type === 'Assignment')!
const parent = fixture.objects.find(o => o.id === job.participation_id)!
const intent = { type: 'Intent', id: 'Sol', parent_id: parent.agent_id, work: job.work_id,
  purpose: 'Sirius', role: 'Astra', round: 2, count: 5 }
const observation = { type: 'Observation', id: 'Nova', intent_id: intent.id, at: '2026-01-01T00:00:00Z',
  source: 'parent', fact: 'confirmed', external_id: 'Atlas' }

function mount(...facts: Values[]) {
  const objects = fixture.objects.map(row => row.type === 'AgentRole' && row.agent_id === parent.agent_id
    ? { ...row, effective: { enabled: false, count: 0 } } : row)
  const view = projectView({ ...fixture, objects: [...objects, intent, ...facts] })
  const members = view.teams.flatMap(team => team.hubs.flatMap(hub => hub.members))
  const member = members.find(m => m.seat?.id === parent.id)!
  expect(members.filter(m => m.helpers?.records.length)).toEqual([member])
  render(<Observations helpers={member.helpers!} />)
  fireEvent.click(screen.getByText('Internal helpers'))
}

it('keeps the declared round separate from counts and ignores unlinked observations', () => {
  mount(observation, { ...observation, id: 'Vega', source: 'cli', fact: 'Atlas', intent_id: null })
  expect(screen.getByText('Declared · Sirius')).toBeVisible()
  expect(screen.getByText('Role · Astra × 5 · Round · 2')).toBeVisible()
  expect(screen.getByText('Internal reviewers · 0')).toBeVisible()
  expect(screen.getByText(/Confirmed by parent/)).toBeVisible()
  expect(screen.getByText('CLI data · Unknown')).toBeVisible()
  expect(screen.queryByText(/Observed by CLI|Atlas/)).toBeNull()
})

it('shows linked CLI evidence separately from parent confirmation', () => {
  mount(observation, { ...observation, id: 'Vega', source: 'cli', fact: 'Nova' })
  expect(screen.getByText(/Observed by CLI · Nova/)).toBeVisible()
  expect(screen.getByText(/Confirmed by parent/)).toBeVisible()
  expect(screen.queryByText('CLI data · Unknown')).toBeNull()
})

const seen = (source: string, external_id: string | null) => ({ ...observation, id: source + external_id, source, external_id })
it.each([
  ['nothing for a plan nobody confirmed', [], 'open', 0],
  ['one for the word of the parent', [observation], 'open', 1],
  ['the parent\'s two and the one the CLI repeats', [seen('parent', 'A'), seen('parent', 'B'), seen('cli', 'A')], 'open', 2],
  ['one the CLI showed beside the parent\'s', [seen('parent', 'A'), seen('cli', 'C')], 'open', 2],
  ['one for what has no ID', [seen('parent', null), seen('cli', null)], 'open', 1],
  ['nothing once the work is over', [observation], 'completed', 0],
])('counts helpers by what was seen: %s', (_, facts, status, count) => {
  const objects = fixture.objects.map(row => row.id === job.work_id ? { ...row, status } : row)
  const view = projectView({ ...fixture, objects: [...objects, intent, ...facts] } as never)
  const member = view.teams[0]!.hubs.flatMap(h => h.members).find(m => m.seat?.id === parent.id)!
  expect(seenHelpers(member.helpers!)).toBe(count)
})
