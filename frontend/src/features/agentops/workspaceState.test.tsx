import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { TerminalLimitSession } from '../../lib/terminalLimit'
import { LimitTerminalList } from '../aqua/app/LimitTerminalList'
import { RestoreCard } from '../aqua/app/parts'
import type { WorkspaceCheck } from './WorkspaceState'

afterEach(cleanup)

const UNSAVED = 'Unsaved changes: unknown'
const saved: WorkspaceCheck = { state: 'present', directory: 'app/one/Vega', ref: 'refs/heads/Vega', last_sha: 'abcdef1' + '0'.repeat(33) }
const lost: WorkspaceCheck = { ...saved, state: 'missing', reason: 'Temporary workspace lost', reason_code: 'temporary_workspace_lost' }

function restore(check: WorkspaceCheck | undefined, teams = true) {
  render(<RestoreCard rows={[{ id: 'Vega', label: 'Vega', active_member: true, workspace_check: check }]} results={null}
    failedRequest={false} running={false} onRun={vi.fn()} onActive={teams ? vi.fn() : undefined} onClose={vi.fn()} />)
}

function closing(check?: WorkspaceCheck) {
  const row: TerminalLimitSession = { id: 'Vega', label: 'Vega', project: 'app', agent_id: 'Vega', agent_kind: 'shell', created: '',
    last_activity: null, last_opened: null, attached: false, running: false, recent_output: false, activity: 0, memory_bytes: null, workspace_check: check }
  render(<QueryClientProvider client={new QueryClient()}>
    <LimitTerminalList rows={[row]} selected={new Set()} setSelected={vi.fn()} busy={false} actions={null} />
  </QueryClientProvider>)
}

it('says before restoring that a workspace is lost and where its work was', () => {
  restore(lost)
  expect(screen.getByText('Temporary workspace lost')).toBeVisible()
  expect(screen.getByText('app/one/Vega · refs/heads/Vega')).toBeVisible()
  expect(screen.getByText('Last known commit abcdef1')).toBeVisible()
  expect(screen.queryByText(UNSAVED)).toBeNull()
})

it('says in words why a terminal did not come back', async () => {
  vi.resetModules()
  const i18n = await import('../../i18n')
  await i18n.loadDictionaries()
  i18n.setLangForTests('ru')
  const { RestoreCard: Card } = await import('../aqua/app/parts')
  const failed = { ok: false, status: 'failed' as const }
  render(<Card rows={[]} results={[{ id: '1', label: 'Vega', ...failed, error: 'reconciliation_required' }, { id: '2', label: 'Sol', ...failed, error: 'claude: not found' }]}
    failedRequest={false} running={false} onRun={vi.fn()} onActive={vi.fn()} onClose={vi.fn()} />)
  expect(screen.getByText('Vega: Требуется сверка')).toBeVisible()
  expect(screen.getByText('Sol: claude: not found')).toBeVisible()
})

it('adds nothing to the restore card for a workspace in place, or without teams', () => {
  restore(saved)
  expect(screen.queryByText(/app\/one/)).toBeNull()
  cleanup()
  restore(lost, false)
  expect(screen.queryByText('Temporary workspace lost')).toBeNull()
})

it('warns about unsaved work in the list of terminals to close', () => {
  closing(saved)
  expect(screen.getByText('app/one/Vega · refs/heads/Vega')).toBeVisible()
  expect(screen.getByText(UNSAVED)).toBeVisible()
})

it('does not speak of unsaved work where the folder is gone or was never the agent’s own', () => {
  closing(lost)
  expect(screen.getByText('Temporary workspace lost')).toBeVisible()
  expect(screen.queryByText(UNSAVED)).toBeNull()
  cleanup()
  closing()
  expect(screen.queryByText(UNSAVED)).toBeNull()
})
