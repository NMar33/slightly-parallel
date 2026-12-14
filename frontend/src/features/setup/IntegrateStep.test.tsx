import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { IntegrateStep } from './IntegrateStep'
import type { SetupInfo } from './data'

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

describe('IntegrateStep defaults (tk_2fa5ecc6)', () => {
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
