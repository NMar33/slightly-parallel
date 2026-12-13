import fs from 'node:fs'
import path from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  AGENT_PREFIXES,
  AGENT_TOOLS,
  AGENT_TOOL_LABELS,
  agentLabel,
  agentPrefixOf,
  agentToolLabelOf,
  agentToolSlugOf,
  isAgentId,
  toolLabelOf,
  toolOf,
} from './agentLabel'
import { TERMINAL_AGENT_KINDS } from '../lib/terminalLimit'
import { TOOL_LABEL, toolOfProfile, type AgentProfile } from '../features/agents/profile'
import { isAgentMention } from '../features/aqua/app/agentTerminals'
import { limitAgents } from '../features/aqua/app/limitLabels'
import { rowsOf } from '../features/aqua/app/pages/agentsList'
import { selectable } from '../features/aqua/app/pages/AgentsPage'
import { verdict } from '../features/aqua/app/pages/batch'
import { findIds } from '../features/terminal/messageMenu/ids'
import { agentView } from '../features/terminal/messageMenu/records'
import { toolName } from '../features/usage/data'

const SAMPLES = [
  { prefix: 'cc', id: 'cc-1111aaaa', tool: 'claude-code', label: 'Claude Code', kind: 'claude' },
  { prefix: 'codex', id: 'codex-2222bbbb', tool: 'codex', label: 'Codex', kind: 'codex' },
  { prefix: 'oc', id: 'oc-3333c4d5', tool: 'opencode', label: 'OpenCode', kind: 'opencode' },
  { prefix: 'cursor', id: 'cursor-4444dddd', tool: 'cursor', label: 'Cursor', kind: 'cursor' },
  { prefix: 'ag', id: 'ag-5555eeee', tool: 'antigravity', label: 'Antigravity', kind: 'antigravity' },
] as const

function bareProfile(id: string): AgentProfile {
  return {
    agent: {
      agent_id: id, agent_name: id, project: 'demo', created_date: '2612-01',
      last_active: '2026-12-01T10:00:00', message_count: 1, files_touched: [],
    },
    origin: { tool: '', cwd: '', session_ref: '', capture: '', chat_path: '' },
    totals: {
      sessions_n: 0, minutes: 0, turns: 0, days_active: 0, scans_n: 0, files_n: 0,
      lines_add: 0, lines_del: 0, file_entries_n: 0, decisions_n: 0, architecture_n: 0,
      features_n: 0, problems_n: 0, bugs_resolved_n: 0, rules_n: 0, standups_n: 0,
      tasks_n: 0, tasks_handed_n: 0, tasks_done_n: 0, links_n: 0,
    },
    by_day: [], by_hour: new Array(24).fill(0), architecture_kinds: {},
    sessions: [], scans: [], files: [], decisions: [], architecture: [], problems: [],
    rules: [], tasks: [], links: [], parent: null, children: [],
    group: { name: '', members: [] },
  }
}

describe('agentLabel precedence', () => {
  it('operator rename wins over the chat title', () => {
    expect(
      agentLabel({ agent_id: 'cc-abc12345', agent_name: 'setup build', chat_title: 'branchy' }),
    ).toBe('setup build')
  })
  it('chat title fills in when the operator has not renamed', () => {
    expect(
      agentLabel({ agent_id: 'cc-abc12345', agent_name: 'cc-abc12345', chat_title: 'branchy' }),
    ).toBe('branchy')
  })
  it('falls back to the tool default, then the id', () => {
    expect(agentLabel({ agent_id: 'cc-abc12345', created_date: '2608-14' })).toMatch(/^Claude Code/)
    expect(agentLabel({ agent_id: 'ag-5555eeee', created_date: '2608-14' })).toMatch(/^Antigravity/)
    expect(agentLabel({ agent_id: 'mystery' })).toBe('mystery')
  })
})

describe('resumeCommand', () => {
  it('builds per-tool commands and stays silent when it cannot', async () => {
    const { resumeCommand } = await import('../features/project/AgentDrill')
    expect(resumeCommand('claude-code', '/w/app', 'abc-def')).toBe('cd "/w/app" && claude -r abc-def')
    expect(resumeCommand('codex', '', 'xyz')).toBe('codex resume xyz')
    expect(resumeCommand('opencode', '/w', 's1')).toBe('cd "/w" && opencode --session s1')
    expect(resumeCommand('antigravity', '/w', 'conv-1')).toBe('cd "/w" && agy --conversation conv-1')
    expect(resumeCommand('mystery', '/w', 's1')).toBe('')
    expect(resumeCommand('claude-code', '/w', '')).toBe('')
  })
})

describe('an agent with no id', () => {
  it('reads as nothing rather than breaking the page', () => {
    expect(agentLabel({ agent_id: null as unknown as string })).toBe('')
    expect(toolOf(undefined)).toBe('')
  })
})

describe('canonical agent ID prefixes across every frontend place', () => {
  it('covers every declared prefix in AGENT_TOOLS', () => {
    expect(SAMPLES.map((s) => s.prefix)).toEqual([...AGENT_PREFIXES])
    expect(AGENT_TOOLS.length).toBe(SAMPLES.length)
  })

  it.each(SAMPLES)('recognizes $prefix ($id → $tool / $label) everywhere', ({ prefix, id, tool, label, kind }) => {
    expect(agentPrefixOf(id)).toBe(prefix)
    expect(agentToolSlugOf(id)).toBe(tool)
    expect(agentToolLabelOf(id)).toBe(label)
    expect(toolLabelOf(tool)).toBe(label)
    expect(AGENT_TOOL_LABELS[tool]).toBe(label)
    expect(isAgentId(id)).toBe(true)

    // Terminal prose & mention detection
    expect(findIds(`чат ${id} готов`)).toEqual([{ id, kind: 'agent', start: 4, length: id.length }])
    expect(findIds(`/chats/${id}/chat.md`)).toEqual([{ id, kind: 'agent', start: 7, length: id.length }])
    expect(isAgentMention(id)).toBe(true)

    // Labels, profiles, record cards, usage, agents list, terminal limits
    expect(toolOf(id)).toBe(label)
    expect(agentLabel({ agent_id: id, created_date: '2612-01' })).toMatch(new RegExp(`^${label}`))
    expect(toolOfProfile(bareProfile(id))).toBe(tool)
    expect(TOOL_LABEL[tool]).toBe(label)
    expect(agentView({ agent: { agent_id: id, project: 'demo' } }).tool).toBe(tool)
    expect(agentView({ agent: { agent_id: id, session_ref: 'ses-1', project: 'demo' } }).canResume).toBe(tool !== 'cursor')
    expect(toolName(tool)).toBe(label)
    const [row] = rowsOf(
      [{ agent_id: id, name: '', tool: '', resumable: tool !== 'cursor', last_active: null, turns_7d: 0, times: [] }],
      () => null,
      1_700_000_000,
    )
    expect(row!.toolName).toBe(label)
    if (tool === 'antigravity') {
      expect(row!.cmd).toBe('agy')
      expect(selectable(row!)).toBe(true)
      expect(verdict({ id: 't1', state: 'working', program: 'agy' }, 'agy', id)).toEqual({ state: 'started' })
      expect(verdict({ id: 't1', state: 'working', program: 'agy.1234.old' }, 'agy', id)).toEqual({ state: 'started' })
    }
    expect(TERMINAL_AGENT_KINDS).toContain(kind)
    expect(limitAgents[kind]).toBe(label)
  })

  it('rejects non-ids and malformed suffixes', () => {
    for (const bad of ['', 'oc-assigned', 'ag-zzzzzzzz', 'cc-1111AAAA', 'ag-1234', 'ag-123456789', 'xag-5555eeee']) {
      expect(isAgentId(bad)).toBe(false)
      expect(isAgentMention(bad)).toBe(false)
    }
  })
})

describe('guard: no private agent ID prefix lists remain in frontend/src', () => {
  const SRC = path.resolve(__dirname, '..')
  const ALLOWED = path.resolve(__dirname, 'agentLabel.ts')
  const SKIP_DIRS = new Set(['design', 'tour', 'i18n', '__tests__'])
  const PRIVATE_ALT = /\b(?:cc|codex|oc|cursor|ag)\|(?:cc|codex|oc|cursor|ag)\b/
  const PRIVATE_STARTS = /startsWith\(['"](?:cc|codex|oc|cursor|ag)-['"]\)[^\n]{0,200}startsWith\(['"](?:cc|codex|oc|cursor|ag)-['"]\)/

  function walk(dir: string, out: string[] = []): string[] {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.isDirectory()) {
        if (!SKIP_DIRS.has(entry.name)) walk(path.join(dir, entry.name), out)
      } else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.(ts|tsx)$/.test(entry.name)) {
        out.push(path.join(dir, entry.name))
      }
    }
    return out
  }

  it('every frontend file imports prefixes from utils/agentLabel.ts', () => {
    const offenders: string[] = []
    for (const file of walk(SRC)) {
      if (file === ALLOWED) continue
      const text = fs.readFileSync(file, 'utf8')
      const rel = path.relative(SRC, file).replaceAll('\\', '/')
      text.split('\n').forEach((line, idx) => {
        const trimmed = line.trim()
        if (trimmed.startsWith('//') || trimmed.startsWith('*')) return
        if (PRIVATE_ALT.test(line) || PRIVATE_STARTS.test(line)) {
          offenders.push(`${rel}:${idx + 1}: ${trimmed}`)
        }
      })
    }
    expect(offenders).toEqual([])
  })
})
