import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import MirrorScreen from './MirrorScreen'
import type { Mirror } from './mirror'

let active: Mirror
vi.mock('../terminal/Screen', () => ({
  Screen: ({ mirror, onFocus }: { mirror: Mirror; onFocus?: () => void }) => {
    active = mirror
    return <input onFocus={onFocus} onBlur={() => mirror.close(4403)} />
  },
}))

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount() {
  const reads: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    reads.push(url)
    return Response.json({})
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <MirrorScreen agentId="Nova" token="" project="site" sid="Atlas" />
  </QueryClientProvider>)
  return { reads }
}

const notice = (viewCount: number, replacing = false) => act(() => {
  active.receive(JSON.stringify({ type: 'owner', view_id: null, generation: 2, view_count: viewCount,
    cols: 80, rows: 24, replacing }))
})

it('hides the corner badge for an ordinary single chat window without extra fetches', () => {
  const { reads } = mount()
  expect(screen.queryByRole('button')).toBeNull()
  notice(1, false)
  expect(screen.queryByRole('button')).toBeNull()
  expect(reads).toEqual([])
})

it('shows a compact badge only when more than one mirror is open or while replacing', () => {
  mount()
  notice(2, false)
  const strip = screen.getByRole('button')
  expect(strip.textContent).toBe('Mirror · 2')
  expect(strip).not.toHaveTextContent(/Confirmed working directory|Directory project|Last recorded turn/)
  notice(2, true)
  expect(strip).toHaveTextContent('A participant is being replaced. Input will go to the previous participant.')
  fireEvent.click(strip)
  expect(strip.textContent).toBe('A participant is being replaced. Input will go to the previous participant.')
  notice(2, false)
  expect(strip.textContent).toBe('Mirror · 2')
  notice(1, false)
  expect(screen.queryByRole('button')).toBeNull()
})

it('shows the revocation alert when the mirror closes with 4403', () => {
  mount()
  fireEvent.blur(screen.getByRole('textbox'))
  expect(screen.getByRole('alert')).toHaveTextContent('Access to this view was revoked.')
})
