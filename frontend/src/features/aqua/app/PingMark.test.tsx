import { render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
import { enrolledTabs, PingAgents, PingMark } from './PingMark'
import type { AquaSession } from './model'

it('counts an enrolled chat once across tabs, ignores conflicting and unreadable identities, and clears on toggle', () => {
  const session: AquaSession = { id: 'a', agent_id: 'cc-a', kind: 'resume', state: 'waiting', project: 'sp', label: 'A',
    cwd: '', command: '', task_id: '', created: '', backend: 'tmux', program: '', last_output: 0 }
  const rows = [session, { ...session, id: 'b', agent_id: '' }, { ...session, id: 'c' }, { ...session, id: 'd', agent_id: 'cc-d' }]
  const tabs = { b: { agent_id: 'cc-a', chat: null, title: '' }, c: { agent_id: 'cc-b', chat: null, title: '' } }
  const enrolled = enrolledTabs(rows, tabs, {
    'cc-a': { state: 'unavailable', next_at: null }, 'cc-d': { state: 'unknown', enrollment: 'unknown', next_at: null },
  })
  expect([...enrolled.keys()]).toEqual(['a', 'b'])
  const view = (agents: Map<string, string>) => <PingAgents.Provider value={agents}><PingMark sessions={rows} count /></PingAgents.Provider>
  const result = render(view(enrolled))
  expect(screen.getByRole('img')).toHaveTextContent('1')
  result.rerender(view(enrolledTabs(rows, tabs, {})))
  expect(screen.queryByRole('img')).toBeNull()
})
