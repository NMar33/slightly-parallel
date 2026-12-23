import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import WaitingMessagesPage from './WaitingMessagesPage'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const row = { from_agent: 'operator', to_agent: 'cc-0000000a', sent_at: '2030-01-01T10:00:00Z', reason: 'pending' }

it('names a mode that is not the ordinary one and says a soft message waits by design', async () => {
  vi.stubGlobal('fetch', async (path: string) => Response.json(path === '/api/messages/waiting' ? { total: 4, messages: [
    { ...row, id: 'msg_soft', delivery: 'soft' }, { ...row, id: 'msg_hard', delivery: 'hard', reason: 'hard_busy' },
    { ...row, id: 'msg_normal', delivery: 'normal' }, { ...row, id: 'msg_before' },
  ] } : { drafts: [] }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><WaitingMessagesPage /></MemoryRouter></QueryClientProvider>)
  const line = (id: string) => within(screen.getByText(id).closest('li')!)
  await screen.findByText('msg_soft')
  expect(line('msg_soft').getByText('Without waking (Soft)')).toBeVisible()
  expect(line('msg_soft').getByText('Waits for the agent’s next turn and never wakes it.')).toBeVisible()
  expect(line('msg_hard').getByText('Urgent (Hard)')).toBeVisible()
  expect(line('msg_hard').getByText(/The AgentOps journal is busy/)).toBeVisible()
  for (const id of ['msg_normal', 'msg_before']) {
    expect(line(id).getByText(/Delivery is still pending/)).toBeVisible()
    expect(line(id).queryByText(/Soft|Hard|Ordinary/)).toBeNull()
  }
})
