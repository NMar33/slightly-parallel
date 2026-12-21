import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import { createElement } from 'react'
import { useTerminalActions } from '../../lib/terminal'
import { useAquaActions } from '../aqua/app/api'
import { toast } from 'sonner'
import { expect, it, vi } from 'vitest'
import { qk } from '../../lib/api'
import { notifyTransfer } from './transferNotice'

vi.mock('sonner', () => ({ toast: { warning: vi.fn() } }))

it('warns only on transfer, using the cached agent label or the returned identifier', () => {
  const client = new QueryClient()
  client.setQueryData(qk.snapshot(), { agents: [{ agent_id: 'Vega', agent_name: 'Nova' }] })
  notifyTransfer(client, {})
  expect(toast.warning).not.toHaveBeenCalled()
  notifyTransfer(client, { workspace_transferred_to: 'Vega' })
  expect(toast.warning).toHaveBeenCalledWith('Workspace transferred to Nova. Another participant is working there.')
  notifyTransfer(client, { workspace_transferred_to: 'Sol' })
  expect(toast.warning).toHaveBeenLastCalledWith('Workspace transferred to Sol. Another participant is working there.')
  expect(toast.warning).toHaveBeenCalledTimes(2)
})

it.each([false, true])('passes workspace transfer from both wake paths, resume and each restore row (%s)', async transferred => {
  vi.mocked(toast.warning).mockClear()
  const transfer = transferred ? { workspace_transferred_to: 'Sol' } : {}
  const session = { id: 'Atlas' }
  const results = [{ ...session, ok: true, ...transfer }, { id: 'Nova', ok: true }]
  vi.stubGlobal('fetch', async (url: string) => Response.json(url.endsWith('/restore')
    ? { results } : { session, ...transfer }))
  const client = new QueryClient()
  try {
    const { result } = renderHook(() => ({ terminal: useTerminalActions(), aqua: useAquaActions() }), {
      wrapper: ({ children }) => createElement(QueryClientProvider, { client }, children),
    })
    const { terminal, aqua } = result.current
    await act(async () => {
      await terminal.wake(session.id)
      expect(await aqua.wake(session.id)).toEqual(session)
      expect(await aqua.resumeAgent(session.id, 'Vega')).toEqual({ session, ...transfer })
      expect(await aqua.restore()).toEqual(results)
      await vi.dynamicImportSettled()
    })
    expect(toast.warning).toHaveBeenCalledTimes(transferred ? 4 : 0)
  } finally {
    vi.unstubAllGlobals()
  }
})
