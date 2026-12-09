import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../../../../lib/getJson', () => ({
  postJson: vi.fn(() => Promise.resolve({})),
  getJson: vi.fn((path: string) => Promise.resolve(path.startsWith('/api/time/summary') ? { today_min: path.includes('project=') ? 75 : 190 } : {})),
}))
vi.mock('../../../../lib/uiPrefs', () => ({ persistPref: vi.fn((k: string, v: string) => localStorage.setItem(k, v)) }))

import { HealthLayer, HealthSettings, HealthTint, useHealthEdge } from '.'
import { HealthDay, HealthTitle } from './Health'
import { getHealth, resetHealthStore, setHealthSettings, tick } from './healthModel'

const T0 = new Date(2026, 10, 18, 9, 0, 0).getTime()
let now = T0
const MIN = 60_000

function wrap(children: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{children}</QueryClientProvider>)
}

function Edge() { return <span data-testid="edge">{useHealthEdge() ?? 'none'}</span> }

function workTo(min: number) { act(() => { for (let m = 0; m <= min; m += 1) { now = T0 + m * MIN; tick(now) } }) }

describe('the window parts', () => {
  beforeEach(() => { localStorage.clear(); now = T0; resetHealthStore(() => now) })

  it('the label shows the counter, folded too; the tint and edge appear from yellow', () => {
    workTo(95)
    const { container } = wrap(<><span className="relative"><HealthTint /><HealthTitle folded /></span><Edge /></>)
    expect(container.querySelector('[data-health-label="yellow"]')!.textContent).toBe('1:35')
    expect(container.querySelector('[data-health-tint="yellow"]')).not.toBeNull()
    expect(screen.getByTestId('edge').textContent).toContain('color-mix')
  })

  it('the day\'s health shows the suggestion and its buttons', () => {
    workTo(95)
    const { container } = wrap(<HealthDay project="alpha" onSettings={() => {}} />)
    expect(container.querySelector('[data-health-suggestion="yellow"]')).not.toBeNull()
    expect(container.querySelector('[data-health-did]')).not.toBeNull()
  })

  it('the day\'s health starts a break, and a break shows its window and the folded label says so', async () => {
    workTo(20)
    const onSettings = vi.fn()
    const { container } = wrap(<><HealthTitle folded /><HealthDay project="alpha" onSettings={onSettings} /><HealthLayer top={30} /></>)
    fireEvent.click(container.querySelector('[data-health-gear]')!)
    expect(onSettings).toHaveBeenCalled()
    fireEvent.click(container.querySelector('[data-health-start]')!)
    expect(getHealth().d.away).not.toBeNull()
    expect(container.querySelector('[data-health-break]')).not.toBeNull()
    expect(container.querySelector('[data-health-label="break"]')).not.toBeNull()
    fireEvent.click(container.querySelector('[data-health-done]')!)
    expect(getHealth().d.away).toBeNull()
  })

  it('off: nothing is drawn', () => {
    workTo(160)
    act(() => setHealthSettings({ on: false }))
    const { container } = wrap(<><HealthTint /><HealthTitle folded /><HealthLayer top={0} /><Edge /></>)
    expect(container.querySelector('[data-health-label]')).toBeNull()
    expect(container.querySelector('[data-health-tint]')).toBeNull()
    expect(screen.getByTestId('edge').textContent).toBe('none')
  })

  it('the settings rows carry the off switch', () => {
    wrap(<HealthSettings />)
    fireEvent.click(screen.getAllByRole('radio', { checked: false })[0]!)
    expect(getHealth().s.on).toBe(false)
  })
})
