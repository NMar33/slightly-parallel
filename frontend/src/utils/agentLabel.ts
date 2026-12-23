import { safeParseMs } from './dateUtils'
import { dayMonth } from '../lib/months'

/**
 * Canonical agent ID prefixes, tool metadata, and display label helpers.
 *
 * Every agent chat id starts with a tool prefix followed by `-` and 8 session
 * characters (matching `backend/backend/hookshared.py`):
 * - hex (`[0-9a-f]{8}`): `cc-` (Claude Code), `codex-` (Codex),
 *   `cursor-` (Cursor), `ag-` (Antigravity);
 * - base-36 (`[0-9a-z]{8}`, with at least one digit so plain words such as
 *   `oc-assigned` never match): `oc-` (OpenCode).
 *
 * Every frontend place that recognizes an agent id or maps a prefix to its
 * tool slug, display label, or terminal kind imports from here.
 */

export interface AgentToolSpec {
  readonly prefix: string
  readonly tool: string
  readonly label: string
  readonly terminalKind: 'claude' | 'codex' | 'opencode' | 'cursor' | 'antigravity'
  readonly alnumSuffix?: boolean
}

export const AGENT_TOOLS = [
  { prefix: 'cc', tool: 'claude-code', label: 'Claude Code', terminalKind: 'claude' },
  { prefix: 'codex', tool: 'codex', label: 'Codex', terminalKind: 'codex' },
  { prefix: 'oc', tool: 'opencode', label: 'OpenCode', terminalKind: 'opencode', alnumSuffix: true },
  { prefix: 'cursor', tool: 'cursor', label: 'Cursor', terminalKind: 'cursor' },
  { prefix: 'ag', tool: 'antigravity', label: 'Antigravity', terminalKind: 'antigravity' },
] as const satisfies readonly AgentToolSpec[]

export type AgentPrefix = (typeof AGENT_TOOLS)[number]['prefix']
export type AgentToolSlug = (typeof AGENT_TOOLS)[number]['tool']
export type AgentTerminalKind = (typeof AGENT_TOOLS)[number]['terminalKind']

export const AGENT_PREFIXES: readonly AgentPrefix[] = AGENT_TOOLS.map((spec) => spec.prefix)

export const AGENT_TOOL_LABELS: Record<string, string> = Object.fromEntries(
  AGENT_TOOLS.map((spec) => [spec.tool, spec.label]),
)

const BY_PREFIX = new Map<string, (typeof AGENT_TOOLS)[number]>(
  AGENT_TOOLS.map((spec) => [spec.prefix, spec]),
)

const hexPrefixes = AGENT_TOOLS
  .filter((spec) => !('alnumSuffix' in spec && spec.alnumSuffix))
  .map((spec) => spec.prefix)
  .join('|')
const alnumPrefixes = AGENT_TOOLS
  .filter((spec) => 'alnumSuffix' in spec && spec.alnumSuffix)
  .map((spec) => spec.prefix)
  .join('|')

/** The CLIs that can branch a chat, as termlib.fork_command on the server. */
export const canFork = (tool: string) => tool === 'claude-code' || tool === 'codex'

/** Body of a strict 8-char chat agent id (no surrounding anchors or boundaries). */
export const AGENT_ID_BODY = String.raw`(?:(?:${hexPrefixes})-[0-9a-f]{8}|(?:${alnumPrefixes})-(?=[a-z]{0,7}[0-9])[0-9a-z]{8})`

/** Exact-string matcher for a well-formed chat agent id. */
export const AGENT_ID_EXACT_RE = new RegExp(`^${AGENT_ID_BODY}$`)

/** Global prose/terminal-row matcher: not part of a longer word or name. */
export const AGENT_ID_PROSE_RE = new RegExp(
  String.raw`(?<![\p{L}\p{N}_.-])${AGENT_ID_BODY}(?![\p{L}\p{N}_-])`,
  'gu',
)

/** Known prefix of an agent id (`'ag'` for `'ag-1122aabb'`), or `''`. */
export function agentPrefixOf(agentId: string | null | undefined): string {
  if (!agentId) return ''
  const dash = agentId.indexOf('-')
  if (dash <= 0) return ''
  const head = agentId.slice(0, dash)
  return BY_PREFIX.has(head) ? head : ''
}

/** Canonical tool slug (`'claude-code'`, `'antigravity'`, …) from an agent id prefix, or `''`. */
export function agentToolSlugOf(agentId: string | null | undefined): string {
  return BY_PREFIX.get(agentPrefixOf(agentId))?.tool ?? ''
}

/** Human display label (`'Claude Code'`, `'Antigravity'`, …) from an agent id prefix, or `''`. */
export function agentToolLabelOf(agentId: string | null | undefined): string {
  return BY_PREFIX.get(agentPrefixOf(agentId))?.label ?? ''
}

/** Human display label from a canonical tool slug (`'antigravity'` → `'Antigravity'`), or `fallback`. */
export function toolLabelOf(tool: string | null | undefined, fallback = ''): string {
  if (!tool) return fallback
  return AGENT_TOOL_LABELS[tool] ?? fallback
}

/** True when the entire string is a well-formed agent id with a known prefix. */
export function isAgentId(value: string | null | undefined): boolean {
  return typeof value === 'string' && AGENT_ID_EXACT_RE.test(value)
}

/**
 * Human display label for an agent.
 *
 * Priority: an operator-chosen name (agent_name differing from the raw id)
 * → the name the user gave the chat in their tool (chat_title, e.g. Claude
 * Code /rename) → a readable default for capture agents ("Claude Code ·
 * Aug 14") → the id. The id itself stays the immutable key everywhere;
 * this is presentation.
 */
export function agentLabel(agent: {
  agent_id: string
  agent_name?: string | null
  chat_title?: string | null
  created_date?: string | null
}): string {
  const name = (agent.agent_name ?? '').trim()
  if (name && name !== agent.agent_id) return name

  const title = (agent.chat_title ?? '').trim()
  if (title) return title

  // Rows written by hand or by an old version can lack an agent id.
  const id = agent.agent_id ?? ''
  const tool = toolOf(id)
  if (!tool) return id

  const ms = safeParseMs(agent.created_date ?? '')
  const day = ms
    ? dayMonth(new Date(ms))
    : ''
  return day ? `${tool} · ${day}` : tool
}

/** Which capture tool an agent id came from, by prefix; '' when unknown. */
export function toolOf(agentId: string | null | undefined): string {
  return agentToolLabelOf(agentId)
}
