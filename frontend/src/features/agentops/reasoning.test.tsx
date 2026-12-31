import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { LaunchForm } from './LaunchForm'
import { ModelFields } from './ModelFields'
import { projectView } from './snapshot'
import type { ModelChoice, Values } from './view'

beforeEach(() => vi.stubGlobal('fetch', async () => Response.json({ groups: [] })))
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

let chosen: ModelChoice
function mount(initial: ModelChoice, inheritedCli?: string) {
  function Form() {
    const [value, change] = useState(initial)
    chosen = value
    return <ModelFields value={value} change={change} clis={['claude-code', 'codex']} inheritedCli={inheritedCli} />
  }
  render(<QueryClientProvider client={new QueryClient()}><Form /></QueryClientProvider>)
}
const field = () => screen.getByLabelText('Reasoning')
const levels = () => within(field()).getAllByRole('option').map(o => (o as HTMLOptionElement).value)
const cli = (value: string) => fireEvent.change(screen.getByLabelText('CLI'), { target: { value } })
const common = ['low', 'medium', 'high', 'xhigh', 'max']

it.each([
  ['claude-code', common],
  ['codex', [...common, 'ultra']],
  ['antigravity', ['none', ...common]],
  ['opencode', []],
])('offers the levels of %s', (name, expected) => {
  mount({ cli: name })
  expect(levels()).toEqual(['', ...expected])
  expect(within(field()).getByRole('option', { name: 'CLI default' })).toHaveValue('')
})

it('follows the CLI of the launch defaults, and without one offers what every CLI takes', () => {
  mount({}, 'codex')
  expect(levels()).toContain('ultra')
  cleanup()
  mount({})
  expect(levels()).toEqual(['', ...common])
})

it.each([
  ['codex', 'ultra', 'claude-code'],
  ['antigravity', 'none', 'codex'],
  ['codex', 'high', 'opencode'],
])('drops a level the next CLI does not take: %s %s → %s', (from, reasoning, to) => {
  mount({ cli: from, reasoning })
  cli(to)
  expect(chosen).toEqual({ cli: to })
  expect(field()).toHaveValue('')
})

it('keeps a level both take, also while the name is half typed', () => {
  mount({ cli: 'codex', reasoning: 'high' })
  cli('claude')
  cli('claude-code')
  expect(chosen).toEqual({ cli: 'claude-code', reasoning: 'high' })
})

it('shows a saved level the CLI does not take until it is changed', () => {
  mount({ cli: 'claude-code', reasoning: 'ultra' })
  expect(field()).toHaveValue('ultra')
  fireEvent.change(field(), { target: { value: '' } })
  expect(chosen).toEqual({ cli: 'claude-code' })
  expect(levels()).not.toContain('ultra')
})

it('fits the agents that follow the shared CLI when it changes, and leaves the others', async () => {
  const sent: Values[] = []
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('ops_spawn')) sent.push(JSON.parse(String(init!.body)))
    return Response.json(url.endsWith('ops_spawn') ? { items: [] } : { groups: [] })
  })
  const view = projectView(fixture)
  const draft = (key: string, model: ModelChoice) => ({ key, name: key, role_id: view.roles[0]!.id, model })
  render(<QueryClientProvider client={new QueryClient()}><LaunchForm view={view} team={view.teams[0]!} close={() => {}} kept={{
    team: view.teams[0]!.id, defaults: { start: 'go', model: { cli: 'codex' }, workspace: { type: 'project' } },
    drafts: [draft('Vega', { reasoning: 'ultra' }), draft('Sol', { reasoning: 'high' }), draft('Nova', { cli: 'codex', reasoning: 'ultra' })],
  }} /></QueryClientProvider>)
  const shared = screen.getAllByLabelText('CLI')[0]!
  fireEvent.change(shared, { target: { value: 'claude' } })
  fireEvent.change(shared, { target: { value: 'claude-code' } })
  fireEvent.click(screen.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(sent).toHaveLength(1))
  expect(sent[0]!.defaults).toMatchObject({ cli: 'claude-code' })
  const items = sent[0]!.items as Values[]
  expect(items[0]).not.toHaveProperty('reasoning')
  expect(items[1]).toMatchObject({ reasoning: 'high' })
  expect(items[2]).toMatchObject({ cli: 'codex', reasoning: 'ultra' })
})
