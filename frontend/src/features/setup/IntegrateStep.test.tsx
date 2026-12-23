import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { IntegrateStep } from './IntegrateStep'
import { IntegrationRow } from './parts'
import type { Integration, SetupInfo, ToolKey } from './data'

const INFO: SetupInfo = {
  app_root: '/tmp/sp',
  contract_path: '/tmp/sp/SLIGHTLY-PARALLEL.md',
  contract_exists: true,
  data_root: '/tmp/data',
  example: { project: 'shopfront', enabled: false, present: false, building: false, error: '' },
  api_url: 'http://127.0.0.1:8123',
  integrations: [],
  data_projects: [],
  codex: { state: 'absent', config: '~/.codex/config.toml' },
  antigravity_survey: { state: 'absent', config: '~/.gemini/antigravity-cli/settings.json' },
  adapters: { claude_verified: true, opencode_verified: true, codex_verified: true, cursor_verified: true },
}

describe('IntegrateStep defaults', () => {
  it('ticks Antigravity hooks by default while leaving global survey toggle unchecked', () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <IntegrateStep info={INFO} />
      </QueryClientProvider>,
    )
    const agHooks = screen.getByLabelText(/Antigravity CLI \/ IDE hooks/i) as HTMLInputElement
    const agSurvey = screen.getByLabelText(/Disable Antigravity CLI feedback survey/i) as HTMLInputElement
    expect(agHooks.checked).toBe(true)
    expect(agSurvey.checked).toBe(false)
  })
})

describe('Codex permission for our tools', () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals() })
  const NAME = /Let Codex use Slightly Parallel tools without asking/
  const form = (info: SetupInfo = INFO) => {
    const sent: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
      sent.push(JSON.parse(String(init.body)))
      return Response.json({ dry_run: true, project_code: 'demo', project_dir: '/work/demo', results: [] })
    })
    render(<QueryClientProvider client={new QueryClient()}><IntegrateStep info={info} /></QueryClientProvider>)
    fireEvent.change(screen.getByLabelText('Project code'), { target: { value: 'demo' } })
    fireEvent.change(screen.getByLabelText('Project folder'), { target: { value: '/work/demo' } })
    return sent
  }
  const preview = async (sent: Record<string, unknown>[]) => {
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }))
    await waitFor(() => expect(sent).toHaveLength(1))
    return sent[0]!
  }

  it('is ticked by default, says that it covers every project, and is sent', async () => {
    const sent = form()
    expect(screen.getByRole('checkbox', { name: NAME })).toBeChecked()
    expect(screen.getByText(/for every project/)).toBeVisible()
    expect(await preview(sent)).toMatchObject({ write_codex_hooks: true, write_codex_tool_approvals: true })
  })

  it('says when unticked that an earlier permission stays', async () => {
    const sent = form({ ...INFO, codex: { ...INFO.codex, tools_allowed: true } })
    expect(screen.getByText(/already allowed/)).toBeVisible()
    fireEvent.click(screen.getByRole('checkbox', { name: NAME }))
    expect(screen.getByText(/given earlier is not taken back/)).toBeVisible()
    expect(await preview(sent)).toMatchObject({ write_codex_hooks: true, write_codex_tool_approvals: false })
  })

  it('goes with the Codex hooks and never without them', async () => {
    const sent = form()
    fireEvent.click(screen.getByRole('checkbox', { name: /record Codex chats/ }))
    expect(screen.getByRole('checkbox', { name: NAME })).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: NAME })).not.toBeChecked()
    expect(await preview(sent)).toMatchObject({ write_codex_hooks: false, write_codex_tool_approvals: false })
  })
})

const ALL = { claude: true, codex: true, opencode: true, cursor: true, antigravity: true } as Record<ToolKey, boolean>
const ROW: Integration = {
  project: 'demo', path: '/work/demo', created_date: '2612-14', status: 'fresh', hooks: true, git: true,
  tools: { ...ALL, codex: false, cursor: false, opencode: false, antigravity: false },
}

function row(it: Integration) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const none = () => {}
  render(
    <QueryClientProvider client={qc}>
      <IntegrationRow it={it} installed={ALL} onRefresh={none} onConnect={none} onIgnore={none} onDisconnect={none} onDelete={none} />
    </QueryClientProvider>,
  )
}

describe('hooks Setup leaves as they are', () => {
  it('a hook changed by hand is named with its file, and Connect is not offered over it', () => {
    row({ ...ROW, hooks_not_setups: { codex: { file: '/work/demo/.codex/hooks.json', edited: true, elsewhere: false } } })
    expect(screen.getByText(/was changed by hand, and Setup does not touch it/).textContent).toContain('/work/demo/.codex/hooks.json')
    expect(screen.queryByRole('button', { name: 'Connect Codex' })).toBeNull()
    // A tool that is merely not connected still gets its button.
    expect(screen.getByRole('button', { name: 'Connect Cursor' })).toBeTruthy()
  })

  it("another data folder's hook is named beside this server's own", () => {
    row({ ...ROW, hooks_not_setups: { claude: { file: '/work/demo/.claude/settings.local.json', edited: false, elsewhere: true } } })
    const said = screen.getByText(/for another data folder/).textContent ?? ''
    expect(said).toContain('It goes on recording there')
    expect(said).toContain('/work/demo/.claude/settings.local.json')
  })

  it('a hooks file Setup cannot read is named with the reason, and Connect is not offered over it', () => {
    row({ ...ROW, hooks_not_setups: { cursor: { file: '/work/demo/.cursor/hooks.json', edited: false, elsewhere: false, unreadable: '.cursor/hooks.json exists but is not valid JSON' } } })
    const said = screen.getByText(/Setup cannot read/).textContent ?? ''
    expect(said).toContain('/work/demo/.cursor/hooks.json')
    expect(said).toContain('exists but is not valid JSON')
    expect(screen.queryByRole('button', { name: 'Connect Cursor' })).toBeNull()
  })

  it('nothing is said when every hook is Setup\'s', () => {
    row({ ...ROW, hooks_not_setups: {} })
    expect(screen.queryByText(/changed by hand/)).toBeNull()
    expect(screen.queryByText(/another data folder/)).toBeNull()
  })
})
