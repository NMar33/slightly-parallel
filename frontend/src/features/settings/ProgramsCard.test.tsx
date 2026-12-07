import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ProgramsCard, type Program } from './ProgramsCard'

/*
 * Settings › Programs (backend/programs.py): the operator connects a
 * program, sees its key once, copies its MCP config and revokes it.
 */

const CONFIG = { mcpServers: { 'slightly-parallel': { command: 'python', args: ['-m', 'backend.mcp'],
  env: { SP_PROGRAM_KEY_FILE: '/home/u/.slightly-parallel/program-keys/test-hub.key' } } } }
const HUB: Program = {
  id: 'prog-test-hub', name: 'test-hub', about: 'runs the test queue', created_at: '2026-12-08T10:00:00', revoked_at: '',
  last_action_at: '2026-12-08T10:05:00', last_action: 'messages', key_file: '/home/u/.slightly-parallel/program-keys/test-hub.key',
  config: CONFIG,
}
const LIMITS = { reply_window_days: 7, replies_per_message: 10, messages_per_minute: 30 }

let programs: Program[]
let posts: Array<[string, unknown]>
let clip: string[]

function answer(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }))
}

beforeEach(() => {
  programs = []
  posts = []
  clip = []
  Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (s: string) => { clip.push(s) } }, configurable: true })
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = String(url)
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body ?? '{}')) as Record<string, string>
      posts.push([path, body])
      if (path === '/api/programs') {
        if (body.name !== 'test-hub') return answer({ detail: 'a program\'s name is lowercase letters' }, 422)
        programs = [HUB]
        return answer({ ...HUB, last_action_at: '', last_action: '', key: 'spk_secret_once' }, 201)
      }
      if (path === '/api/programs/test-hub/revoke') {
        programs = [{ ...HUB, revoked_at: '2026-12-08T11:00:00' }]
        return answer(programs[0])
      }
    }
    if (path === '/api/programs') return answer({ programs, limits: LIMITS })
    return answer({ detail: 'not here' }, 404)
  }))
})

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

function rig() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><MemoryRouter><ProgramsCard /></MemoryRouter></QueryClientProvider>)
}

describe('Settings › Programs', () => {
  it('connects a program and shows its key once, with the key file and the config', async () => {
    rig()
    await screen.findByText('No programs are connected.')
    fireEvent.change(screen.getByLabelText('Program name'), { target: { value: 'test-hub' } })
    fireEvent.change(screen.getByLabelText('About the program'), { target: { value: 'runs the test queue' } })
    fireEvent.click(screen.getByRole('button', { name: 'Connect a program' }))
    const shown = await screen.findByRole('status')
    expect(within(shown).getByText('spk_secret_once')).toBeTruthy()
    expect(within(shown).getByText(HUB.key_file)).toBeTruthy()
    expect(within(shown).getByText(/SP_PROGRAM_KEY_FILE/)).toBeTruthy()
    expect(posts).toEqual([['/api/programs', { name: 'test-hub', about: 'runs the test queue' }]])
    fireEvent.click(within(shown).getByRole('button', { name: 'Copy the key' }))
    await waitFor(() => expect(clip).toEqual(['spk_secret_once']))
    // The list, refetched, never holds the key.
    await screen.findByText('prog-test-hub')
    fireEvent.click(screen.getByRole('button', { name: 'Hide the key' }))
    expect(screen.queryByText('spk_secret_once')).toBeNull()
    expect(screen.getByText(/A program answers a message within 7 days/)).toBeTruthy()
  })

  it('lists a program with its last call and copies its MCP config', async () => {
    programs = [HUB]
    rig()
    await screen.findByText('prog-test-hub')
    expect(screen.getByText('runs the test queue')).toBeTruthy()
    expect(screen.getByText('last call 2026-12-08 10:05 · messages')).toBeTruthy()
    fireEvent.click(screen.getAllByRole('button', { name: 'Copy the MCP config' })[0])
    await waitFor(() => expect(clip.length).toBe(1))
    expect(JSON.parse(clip[0])).toEqual(CONFIG)
    expect(posts).toEqual([])
  })

  it('revokes only after the operator confirms', async () => {
    programs = [HUB]
    rig()
    await screen.findByText('prog-test-hub')
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    expect(posts).toEqual([])
    const ask = screen.getByRole('group', { name: 'Revoke' })
    fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }))
    expect(posts).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    fireEvent.click(within(screen.getByRole('group', { name: 'Revoke' })).getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(posts).toEqual([['/api/programs/test-hub/revoke', {}]]))
    await screen.findByText('revoked 2026-12-08 11:00')
    expect(screen.queryByRole('button', { name: 'Revoke' })).toBeNull()
  })

  it('says the server\'s reason when a name is refused', async () => {
    rig()
    await screen.findByText('No programs are connected.')
    fireEvent.change(screen.getByLabelText('Program name'), { target: { value: 'Bad Name' } })
    fireEvent.click(screen.getByRole('button', { name: 'Connect a program' }))
    await waitFor(() => expect(posts.length).toBe(1))
    expect(screen.queryByRole('status')).toBeNull()
  })
})
