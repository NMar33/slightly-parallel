/*
 * What the Setup page reads and writes: the server's setup facts
 * (/api/setup/info) and the integration of a project folder.
 */
import { useQuery } from '@tanstack/react-query'

import { getJson, postJson } from '../../lib/getJson'
import type { ExampleState } from '../example/example'

/** The tools Setup can wire a project to. */
export type ToolKey = 'claude' | 'codex' | 'opencode' | 'cursor' | 'antigravity'
export const TOOL_KEYS: ToolKey[] = ['claude', 'codex', 'opencode', 'cursor', 'antigravity']
export const TOOL_NAMES: Record<ToolKey, string> = { claude: 'Claude Code', codex: 'Codex', opencode: 'OpenCode', cursor: 'Cursor', antigravity: 'Antigravity CLI / IDE' }

export interface ComputerState {
  autostart: { on: boolean; paths: string[] }
  shortcut: { on: boolean; paths: string[] }
  system: 'linux' | 'mac' | 'windows'
  /** A test server: it does not change this computer. */
  sandbox: boolean
}

/** An agent whose chat folder a project holds while it is a member of other projects. */
export interface HeldChat {
  agent_id: string
  also_in: string[]
}

export interface SetupInfo {
  app_root: string
  contract_path: string
  contract_exists: boolean
  data_root: string
  /** The example project (backend/example.py): on, there, being played. */
  example: ExampleState
  api_url: string
  integrations: Integration[]
  /** Every project Slightly Parallel holds data for, registered or not. */
  data_projects: Array<{
    code: string
    chats: number
    rows: number
    /** The agents whose chat holds the project back from a delete: each is a
     *  member elsewhere, and its chat can move to one of `also_in`. */
    held?: HeldChat[]
  }>
  /** `tools_allowed`: Codex already runs every Slightly Parallel tool without asking. `other_data_folder`: a foreign notify in Setup's form for another data folder. `mcp_table_kept`: our MCP table is not as Setup writes it, and Setup leaves it. */
  codex: { state: 'installed' | 'foreign' | 'absent' | 'unreadable'; config: string; error?: string; other_data_folder?: boolean; mcp_table_kept?: boolean; tools_allowed?: boolean | null }
  antigravity_survey?: { state: 'off' | 'on' | 'absent' | 'unreadable'; config: string; error?: string }
  /** Which tools this computer has (the command, or its settings folder). */
  tools_installed?: Record<ToolKey, boolean>
  /** Start at login and the shortcut (backend/autostart.py). */
  computer?: ComputerState
  adapters: {
    claude_verified: boolean
    opencode_verified: boolean
    codex_verified: boolean
    cursor_verified: boolean
  }
}

export interface Integration {
  project: string
  path: string
  created_date: string
  status: 'fresh' | 'stale' | 'missing'
  hooks: boolean
  /** Which tools record their chats in this project. */
  tools?: Record<ToolKey, boolean>
  /** Hooks files Setup leaves as they are: a line changed by hand, a line for another data folder, or a file Setup cannot read (`unreadable` is why). */
  hooks_not_setups?: Partial<Record<ToolKey, { file: string; edited: boolean; elsewhere: boolean; unreadable?: string }>>
  /** Sessions of the last week a tool ran here and nothing recorded. */
  lost?: Partial<Record<ToolKey, number>>
  /** Sessions nothing recorded that can be imported from the tool's own log. */
  importable?: Partial<Record<ToolKey, number>>
  /** Tools the operator said need no recording here. */
  ignored?: ToolKey[]
  git: boolean
}

export interface OpencodeWatchOffer {
  worktrees: number
  file: string
  action: string
  patterns: string[]
  content: string
}

export interface IntegrateResult {
  dry_run: boolean
  project_code: string
  project_dir: string
  results: Array<{ file: string; action: string; content: string; notice?: string }>
  opencode_watch_offer?: OpencodeWatchOffer
}

export const SETUP_INFO_KEY = ['setup', 'info'] as const

/** The operator says a tool needs no recording in a project (or takes it back). */
export const postIgnore = (project: string, tool: ToolKey, ignored = true) =>
  postJson<{ ignored: string[] }>('/api/capture/ignore', { project, tool, ignored })

export function useSetupInfo() {
  return useQuery({
    queryKey: SETUP_INFO_KEY,
    queryFn: ({ signal }) => getJson<SetupInfo>('/api/setup/info', signal),
  })
}

export const postIntegrate = (body: Record<string, unknown>) =>
  postJson<IntegrateResult>('/api/setup/integrate', body)
