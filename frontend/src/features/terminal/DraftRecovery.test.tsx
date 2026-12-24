import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { MemoryRouter } from 'react-router-dom'
import WaitingMessagesPage from '../../pages/WaitingMessagesPage'
import { DraftRecovery, ForceDeliveryNotice } from './DraftRecovery'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

describe('DraftRecovery and one-time force-delivery notice', () => {
  it('offers Restore, Copy and Dismiss for the copy a tab still holds', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ dismissed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    )
    vi.stubGlobal('fetch', fetchMock)
    wrap(<DraftRecovery draft={{ id: 't11aa22bb', agent_id: 'ag-11aa22bb', copy: '1000-abcd' }} />)
    expect(screen.getByText(/Your terminal draft was saved\./)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Restore draft' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Copy draft' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      '/api/terminal/drafts/t11aa22bb/dismiss',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ copy: '1000-abcd' }) }),
    ))
  })

  it('names an earlier copy as complete and offers Copy and Dismiss, not Restore', () => {
    wrap(<DraftRecovery draft={{ id: 'lossy-t11aa22bb-1000-abcd', terminal_id: 't11aa22bb', agent_id: 'ag-11aa22bb', lossy: false }} />)
    expect(screen.getByText(/An earlier draft of this terminal was saved in full\./)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restore draft' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Copy draft' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeInTheDocument()
  })

  it('shows best-effort warning, Copy/Dismiss, and one-time notice for lossy restored drafts', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ dismissed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    )
    vi.stubGlobal('fetch', fetchMock)

    wrap(
      <DraftRecovery
        draft={{ id: 'lossy-t11aa22bb-1000-abcd', terminal_id: 't11aa22bb', agent_id: 'ag-11aa22bb', lossy: true, restored: true }}
        forceNotice={{ agent_id: 'ag-11aa22bb', minutes: 45 }}
      />,
    )
    expect(screen.getByText(/could not be saved losslessly and was restored best-effort/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restore draft' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Copy draft' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeInTheDocument()
    expect(screen.getByText(/Force draft delivery ran after 45 min/i)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      '/api/terminal/drafts/lossy-t11aa22bb-1000-abcd/dismiss',
      expect.objectContaining({ method: 'POST' }),
    ))

    fireEvent.click(screen.getByRole('button', { name: 'Got it' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      '/api/terminal/drafts/force-notice/dismiss',
      expect.objectContaining({ method: 'POST' }),
    ))
  })

  it('renders standalone ForceDeliveryNotice when no lossy draft row is shown on the tab', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ dismissed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    )
    vi.stubGlobal('fetch', fetchMock)

    wrap(<ForceDeliveryNotice notice={{ agent_id: 'ag-11aa22bb', minutes: 45 }} />)
    expect(screen.getByText(/Force draft delivery ran after 45 min/i)).toBeInTheDocument()
    expect(screen.getByText('ag-11aa22bb')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Got it' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      '/api/terminal/drafts/force-notice/dismiss',
      expect.objectContaining({ method: 'POST' }),
    ))
  })

  it('shows visible error status when Dismiss or Got it returns 503', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: 'unavailable' }), { status: 503, headers: { 'Content-Type': 'application/json' } }),
    )
    vi.stubGlobal('fetch', fetchMock)

    wrap(
      <DraftRecovery
        draft={{ id: 'lossy-t11aa22bb-1000-abcd', terminal_id: 't11aa22bb', agent_id: 'ag-11aa22bb', lossy: true, restored: true }}
        forceNotice={{ agent_id: 'ag-11aa22bb', minutes: 45 }}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(await screen.findByText('Could not dismiss the saved draft.')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Got it' }))
    expect(await screen.findByText('Could not dismiss the notice.')).toBeInTheDocument()

    cleanup()
    wrap(<ForceDeliveryNotice notice={{ agent_id: 'ag-11aa22bb', minutes: 45 }} />)
    fireEvent.click(screen.getByRole('button', { name: 'Got it' }))
    expect(await screen.findByText('Could not dismiss the notice.')).toBeInTheDocument()
  })

  it('embeds force_delivery_notice only on the matching agent card on WaitingMessagesPage (never on another agent)', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url === '/api/terminal/drafts') {
        return Promise.resolve(new Response(JSON.stringify({
          drafts: [
            { id: 'lossy-t11aa22bb-1000-aaaa', terminal_id: 't11aa22bb', agent_id: 'ag-11aa22bb', lossy: true, restored: true },
            { id: 'lossy-t22bb33cc-2000-bbbb', terminal_id: 't22bb33cc', agent_id: 'ag-22bb33cc', lossy: true, restored: true },
          ],
          force_delivery_notice: { agent_id: 'ag-22bb33cc', minutes: 45 },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      }
      return Promise.resolve(new Response(JSON.stringify({ total: 0, messages: [] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }))
    })
    vi.stubGlobal('fetch', fetchMock)

    wrap(<MemoryRouter><WaitingMessagesPage /></MemoryRouter>)
    const noticeText = await screen.findByText(/Force draft delivery ran after 45 min/i)
    const noticeCard = noticeText.closest('div.rounded-card')
    expect(noticeCard).not.toBeNull()
    expect(noticeCard?.textContent).toContain('ag-22bb33cc')
    expect(noticeCard?.textContent).not.toContain('ag-11aa22bb')
  })
})
