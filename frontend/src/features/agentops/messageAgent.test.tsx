import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { MessageAgent } from './MessageAgent'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const agent = { id: 'cc-0000000a', name: 'Lyra' }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const pick = (name: string) => fireEvent.click(screen.getByRole('radio', { name }))

function mount(answers: Response[]) {
  const calls: Record<string, unknown>[] = []
  vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
    calls.push(JSON.parse(String(init.body)))
    return answers.shift()!
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <MessageAgent to={agent} title="Write" close={() => {}} />
  </QueryClientProvider>)
  fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'Check your terminal' } })
  return calls
}
const sent = (body: object) => Response.json({ message: { id: 'msg_1' }, ...body })

it('names no mode in an ordinary message', async () => {
  const calls = mount([sent({ delivered_via: 'terminal' })])
  expect(screen.getByRole('radio', { name: 'Ordinary' })).toHaveAttribute('aria-checked', 'true')
  click('Send')
  expect(await screen.findByRole('status')).toHaveTextContent('delivered')
  expect(Object.keys(calls[0]!).sort()).toEqual(['request_id', 'text', 'to'])
})

it('explains that a soft message waits by design', async () => {
  const calls = mount([sent({ message: { id: 'msg_1', wait_reason: '' } })])
  pick('Without waking (Soft)')
  click('Send')
  expect(await screen.findByRole('status')).toHaveTextContent('Waits for the agent’s next turn and never wakes it.')
  expect(calls[0]).toMatchObject({ delivery: 'soft' })
})

it('shows why an urgent message waits', async () => {
  const calls = mount([sent({ message: { id: 'msg_1', wait_reason: 'hard_unavailable' } })])
  pick('Urgent (Hard)')
  click('Send')
  expect(await screen.findByRole('status')).toHaveTextContent('Urgent delivery is unavailable.')
  expect(calls[0]).toMatchObject({ delivery: 'hard' })
})

it('keeps the request ID for a retry and changes it with the mode', async () => {
  const refused = () => Response.json({ detail: 'Hard delivery requires a current grant' }, { status: 403 })
  const calls = mount([refused(), refused(), sent({ delivered_via: 'terminal' })])
  pick('Urgent (Hard)')
  click('Send')
  expect(await screen.findByRole('alert')).toHaveTextContent('Hard delivery requires a current grant')
  click('Send')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(await screen.findByRole('alert')).toBeVisible()
  expect(calls[1]).toEqual(calls[0])
  pick('Ordinary')
  click('Send')
  await screen.findByRole('status')
  expect(calls[2]!.request_id).not.toBe(calls[0]!.request_id)
})
