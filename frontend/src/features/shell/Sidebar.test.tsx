import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { qk } from '../../lib/api'
import { flushPrefs } from '../../lib/uiPrefs'
import { Sidebar } from './Sidebar'

function mount(codes = ['alpha', 'beta', 'gamma'], collapsed = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  queryClient.setQueryData(qk.snapshot(), {
    projects: codes.map(code => ({ code, open_tasks: 0 })),
    agents: codes.map(code => ({
      agent_id: `agent-${code}`, agent_name: `Agent ${code}`, project: code, message_count: 0,
    })),
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter><Sidebar collapsed={collapsed} onToggle={() => {}} /></MemoryRouter>
    </QueryClientProvider>,
  )
}

const projectNav = () => within(screen.getByRole('navigation', { name: 'Projects' }))
const projectLinks = () => projectNav().getAllByRole('link').map(link => link.getAttribute('href'))
  .filter(href => href?.startsWith('/project/'))
const button = (name: string) => projectNav().getByRole('button', { name })

describe('sidebar project preferences', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      headers: { 'Content-Type': 'application/json' },
    })))
  })
  afterEach(() => {
    flushPrefs()
    vi.unstubAllGlobals()
  })

  it('remembers individual and global disclosures without hiding project links', () => {
    mount()
    const alpha = button('Collapse agents in alpha')
    const controlled = document.getElementById(alpha.getAttribute('aria-controls')!)
    expect(alpha).toHaveAttribute('aria-expanded', 'true')
    expect(controlled).toContainElement(projectNav().getByRole('link', { name: /^Agent alpha/ }))
    fireEvent.click(alpha)
    expect(alpha).toHaveAttribute('aria-expanded', 'false')
    expect(projectNav().queryByRole('link', { name: /^Agent alpha/ })).toBeNull()
    expect(projectNav().getByRole('link', { name: /^Agent beta/ })).toBeVisible()
    cleanup()
    mount()
    expect(button('Expand agents in alpha')).toHaveAttribute('aria-expanded', 'false')

    const all = button('Collapse all project agents')
    const panels = all.getAttribute('aria-controls')!.split(' ').map(id => document.getElementById(id))
    expect(panels).toHaveLength(3)
    expect(panels.every(panel => panel !== null)).toBe(true)
    expect(panels.some(panel => !panel!.hidden)).toBe(true)
    fireEvent.click(all)
    expect(all).toHaveAttribute('aria-expanded', 'false')
    expect(panels.every(panel => panel!.hidden)).toBe(true)
    expect(projectNav().queryAllByRole('tree')).toHaveLength(0)
    expect(projectLinks()).toHaveLength(3)
    cleanup()
    mount(['alpha', 'beta', 'gamma', 'delta'])
    expect(projectNav().queryAllByRole('tree')).toHaveLength(0)
    expect(projectLinks()).toHaveLength(4)
    fireEvent.click(button('Expand all project agents'))
    expect(projectNav().getAllByRole('tree')).toHaveLength(4)
  })

  it('remembers order in both sidebar layouts and includes new projects', () => {
    mount()
    fireEvent.click(button('Reorder projects'))
    const move = button('Move gamma up')
    move.focus()
    fireEvent.click(move)
    expect(move).toHaveFocus()
    expect(projectNav().getByRole('status')).toHaveTextContent('gamma moved to position 2 of 3')
    expect(projectLinks()).toEqual(['/project/alpha', '/project/gamma', '/project/beta'])
    cleanup()

    mount(['beta', 'delta', 'gamma'])
    expect(projectLinks()).toEqual(['/project/gamma', '/project/beta', '/project/delta'])
    expect(button('Reorder projects')).toHaveAttribute('aria-pressed', 'false')
    cleanup()
    mount(['beta', 'delta', 'gamma'], true)
    expect(projectLinks()).toEqual(['/project/gamma', '/project/beta', '/project/delta'])
  })
})
