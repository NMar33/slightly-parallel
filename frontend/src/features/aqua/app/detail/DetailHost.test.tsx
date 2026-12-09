import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { useRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useModalA11y } from '../../../project/useModalA11y'
import { TitlePopover } from '../parts'
import { DetailHost, type DetailPanels } from './DetailHost'
import { closeDetail, openDetail, settleDetail, toggleDetail } from './detailStore'

/** A panel that reads, as the real ones do: its query lives only while it is open. */
function Reading() {
  const { data } = useQuery({ queryKey: ['probe'], queryFn: () => 'read', refetchInterval: 1000 })
  return <p>{data ?? 'reading'}</p>
}

/** A panel with a dialog of its own inside it. */
function WithDialog() {
  const [open, setOpen] = useState(false)
  return <>
    <button type="button" onClick={() => setOpen(true)}>Ask</button>
    {open && <Inner onClose={() => setOpen(false)} />}
  </>
}
function Inner({ onClose }: { onClose: () => void }) {
  const ref = useRef<HTMLDivElement>(null)
  useModalA11y(ref, onClose)
  return <div ref={ref} role="dialog" aria-modal="true" aria-label="Inner"><button type="button">Inner ok</button></div>
}

const panels: DetailPanels = {
  resources: { title: () => 'System resources', Panel: Reading },
  clock: { title: () => 'Clock', Panel: WithDialog },
}

function world() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const refocus = vi.fn(() => screen.getByTestId('terminal').focus())
  const keys: string[] = []
  render(
    <QueryClientProvider client={client}>
      {/* A title-row square: hover shows its card, a click opens its panel. */}
      <TitlePopover label="Meter card" hover onActivate={(from) => toggleDetail({ kind: 'resources' }, from)}
        control={(_open, activate) => <button type="button" data-title-control onClick={activate}>Meter</button>}>
        {() => <span>numbers now</span>}
      </TitlePopover>
      <button type="button" onClick={(event) => toggleDetail({ kind: 'clock' }, event.currentTarget)}>Clock square</button>
      <textarea className="xterm-helper-textarea" data-testid="terminal" aria-label="Terminal input" onKeyDown={(event) => keys.push(event.key)} />
      <DetailHost top={34} refocus={refocus} openChat={() => {}} hasChat={() => false} openTab={() => {}} front="" panels={panels} />
    </QueryClientProvider>,
  )
  return { client, refocus, keys, terminal: screen.getByTestId('terminal') }
}

afterEach(() => {
  act(() => closeDetail('yield'))
  settleDetail(() => {})
  cleanup()
})

describe('the detail window over the terminal', () => {
  it('opens a panel by a click on its square, closes it on Escape, and Escape never reaches the terminal', async () => {
    const { keys, terminal } = world()
    act(() => terminal.focus())
    fireEvent.click(screen.getByRole('button', { name: 'Meter' }))
    const sheet = screen.getByRole('dialog', { name: 'System resources' })
    expect(sheet).toHaveAttribute('aria-modal', 'true')
    expect(await within(sheet).findByText('read')).toBeTruthy()
    // The keys go to the panel while it is open; an Escape sent at the terminal is caught on the way down.
    fireEvent.keyDown(terminal, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(keys).toEqual([])
    // With the panel closed, Escape is the terminal's again.
    fireEvent.keyDown(terminal, { key: 'Escape' })
    expect(keys).toEqual(['Escape'])
  })

  it('gives the keyboard back to the square on Escape, without opening its card; to the terminal on the close button and the scrim', async () => {
    const { refocus, terminal } = world()
    const meter = screen.getByRole('button', { name: 'Meter' })
    act(() => meter.focus())
    // Focus opens the card; the click closes it and opens the panel instead of pinning it.
    expect(screen.getByRole('group', { name: 'Meter card' })).toBeTruthy()
    fireEvent.click(meter)
    expect(screen.queryByRole('group', { name: 'Meter card' })).toBeNull()
    const sheet = screen.getByRole('dialog', { name: 'System resources' })
    // The sheet takes the keyboard: the close button first.
    expect(document.activeElement).toBe(within(sheet).getByRole('button', { name: 'Close' }))
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(meter)
    expect(screen.queryByRole('group', { name: 'Meter card' })).toBeNull()
    expect(refocus).not.toHaveBeenCalled()

    fireEvent.click(meter)
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(refocus).toHaveBeenCalledTimes(1)
    expect(document.activeElement).toBe(terminal)

    fireEvent.click(meter)
    // The scrim: the button behind the sheet, outside it.
    const scrim = screen.getAllByRole('button', { name: 'Close' }).find((button) => !button.closest('[role="dialog"]'))!
    fireEvent.click(scrim)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(refocus).toHaveBeenCalledTimes(2)
  })

  it('gives the keyboard to the terminal on Escape when the square that opened the panel is hidden by now', () => {
    const { refocus, terminal } = world()
    const meter = screen.getByRole('button', { name: 'Meter' })
    fireEvent.click(meter)
    expect(screen.getByRole('dialog')).toBeTruthy()
    // The window narrowed and the title row folded the square away: it can no longer take the focus
    // (jsdom has no layout, so a disabled button stands in for a hidden one).
    ;(meter as HTMLButtonElement).disabled = true
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(refocus).toHaveBeenCalledTimes(1)
    expect(document.activeElement).toBe(terminal)
  })

  it('closes a dialog open inside the panel first, then the panel', () => {
    const { keys, terminal } = world()
    fireEvent.click(screen.getByRole('button', { name: 'Clock square' }))
    fireEvent.click(screen.getByRole('button', { name: 'Ask' }))
    expect(screen.getByRole('dialog', { name: 'Inner' })).toBeTruthy()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: 'Inner' })).toBeNull()
    expect(screen.getByRole('dialog', { name: 'Clock' })).toBeTruthy()
    fireEvent.keyDown(terminal, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(keys).toEqual([])
  })

  it('leaves an Escape that ends an input method composition alone', () => {
    world()
    fireEvent.click(screen.getByRole('button', { name: 'Clock square' }))
    fireEvent.keyDown(document.activeElement!, { key: 'Escape', isComposing: true })
    expect(screen.getByRole('dialog', { name: 'Clock' })).toBeTruthy()
  })

  it('shows one panel at a time: another square switches it, its own square closes it', () => {
    world()
    fireEvent.click(screen.getByRole('button', { name: 'Meter' }))
    fireEvent.click(screen.getByRole('button', { name: 'Clock square' }))
    expect(screen.getAllByRole('dialog').map((d) => d.getAttribute('aria-label'))).toEqual(['Clock'])
    fireEvent.click(screen.getByRole('button', { name: 'Clock square' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('closes an open title-row card when a panel opens, and opens no card by hover while it is open', () => {
    world()
    const meter = screen.getByRole('button', { name: 'Meter' })
    fireEvent.mouseEnter(meter)
    expect(screen.getByRole('group', { name: 'Meter card' })).toBeTruthy()
    act(() => openDetail({ kind: 'clock' }))
    expect(screen.queryByRole('group', { name: 'Meter card' })).toBeNull()
    fireEvent.mouseLeave(meter.parentElement!)
    fireEvent.mouseEnter(meter)
    expect(screen.queryByRole('group', { name: 'Meter card' })).toBeNull()
  })

  it('mounts no query while its panel is closed, and drops it on the close', async () => {
    const { client } = world()
    const probe = () => client.getQueryCache().find({ queryKey: ['probe'] })
    expect(probe()).toBeUndefined()
    act(() => openDetail({ kind: 'resources' }))
    await screen.findByText('read')
    expect(probe()?.getObserversCount()).toBe(1)
    act(() => closeDetail())
    expect(probe()?.getObserversCount()).toBe(0)
  })

  it('draws nothing for a square whose panel is not built', () => {
    world()
    act(() => openDetail({ kind: 'timer' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})
