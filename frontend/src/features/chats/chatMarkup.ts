import { ApiError, getJson, postJson } from '../../lib/getJson'

/** Mandatory disclaimer shown whenever agent-authored technical findings are expanded. */
export const AGENT_INTERPRETATION_DISCLAIMER = 'Интерпретация агента, возможны ошибки'

export type MemoryDepth = 'log' | 'quotes' | 'highlights'
export type MemoryScopeSource = 'chat' | 'project' | 'global'
export type MemoryChoiceMode = 'inherit' | 'on' | 'off'

export interface ChatMemoryStateView {
  enabled: boolean
  source: MemoryScopeSource
  chat_mode: MemoryChoiceMode
  project_mode: MemoryChoiceMode
  global_enabled: boolean
  project: string
}

export interface ProjectMemoryRow {
  project: string
  own: boolean | null
  mode: MemoryChoiceMode
  enabled: boolean
  source: 'project' | 'global'
  global_enabled?: boolean
}

export interface ProjectsMemoryOverview {
  global_enabled: boolean
  projects: ProjectMemoryRow[]
}

export interface ChatMemoryCoverage {
  total_turns: number
  unmarked_turns: number[]
  unfragmented_turns: number[]
  skipped_turns: number[]
}

export interface ChatTopicView {
  id: string
  created_at: string
  tasks: string[]
  cores: string[]
  fragment_ids?: string[]
}

export interface PairedContextView {
  direction: '<' | '>'
  addr: string
  quotes: string[]
  question_tail?: string
  total_tokens?: number
}

export interface FragmentQuoteItem {
  addr: string
  turn: number
  side: 'u' | 'a' | 'm'
  author?: string
  msg_id?: string
  weight: number
  quotes: string[]
  paired_context?: PairedContextView | null
  paired_contexts?: PairedContextView[]
}

export interface FragmentHighlightMessage {
  addr: string
  turn: number
  side: 'u' | 'a' | 'm'
  author?: string
  msg_id?: string
  weight: number
  operator_tags?: string[]
  full: boolean
  shown_tokens: number
  total_tokens: number
  quotes: string[]
  full_text?: string | null
  paired_context?: PairedContextView | null
  paired_contexts?: PairedContextView[]
}

export function pairedContextsOf(item: { paired_context?: PairedContextView | null; paired_contexts?: PairedContextView[] }): PairedContextView[] {
  if (Array.isArray(item.paired_contexts) && item.paired_contexts.length > 0) return item.paired_contexts
  return item.paired_context ? [item.paired_context] : []
}

export interface FragmentWorkSummary {
  addr: string
  desc: string
  files: string[]
  tokens_est: number
}

export interface FragmentHighlightsView {
  messages: FragmentHighlightMessage[]
  work: FragmentWorkSummary | null
}

export interface ExpandedMessageView {
  addr: string
  turn: number
  side: 'u' | 'a' | 'm'
  msg_id?: string
  text: string
  tokens_est: number
}

export interface ExpandedWorkView {
  addr: string
  disclaimer: string
  desc: string
  where: string[]
  findings: string[]
  tokens_est: number
}

export type ExpandedItemView = ExpandedMessageView | ExpandedWorkView

export interface ChatLineageParent {
  chat: string
  up_to_turn?: number | null
  added_at?: string
  source?: string
}

export interface ChatLineageDoc {
  snapshot_id?: number
  inherited_from: ChatLineageParent[]
  suppressed_auto_forks?: string[]
}

export interface ChatLineageResponse {
  project: string
  agent_id: string
  lineage: ChatLineageDoc
  effective_cutoffs: Record<string, number>
  ancestor_order: string[]
}

export interface FragmentRevokedInvalidationView {
  from_chat?: string
  from_frag?: string
  target: string
  revoked_at?: string
  revoked_by?: string
}

export interface ChatFragmentView {
  id: string
  topic: string
  turns: number[]
  importance: number
  importance_effective: number
  weight_override?: number | null
  memory_weight?: number
  invalidates?: string[]
  invalidation_edges?: Array<Record<string, unknown>>
  revoked_invalidations?: FragmentRevokedInvalidationView[]
  operator_tags: string[]
  tasks: string[]
  cores: string[]
  created_at: string
  git_sha?: string
  tokens_est: number
  log: string
  quotes?: FragmentQuoteItem[]
  highlights?: FragmentHighlightsView
}

export interface ChatMemoryResponse {
  project: string
  agent_id: string
  state?: ChatMemoryStateView
  coverage: ChatMemoryCoverage
  topics: ChatTopicView[]
  fragments: ChatFragmentView[]
  expanded?: Record<string, ExpandedItemView>
  markup_by_turn?: Record<string, unknown>
}

export interface FragmentPatchBody {
  importance?: number
  weight_override?: number | null
  turns?: number[]
  tasks?: string[]
  cores?: string[]
  revoked_invalidations?: Array<string | FragmentRevokedInvalidationView>
}

export type FragmentPatchPayload = FragmentPatchBody

const FENCE_OPEN_RE = /^[ ]{0,3}(`{3,}|~{3,})(.*)$/
const CMD_LINE_RE = /^[ \t]*#([uam])\(([^()\r\n]*)\)[ \t]*$/
const WEIGHT_TOKEN_RE = /^(?:([<>])?([0-4])|([0-4])([<>])?)$/
const MSG_ID_RE = /^[A-Za-z][A-Za-z0-9_.:-]{0,79}$/
const AGENT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/
const INT_RE = /^\d{1,9}$/

function parseWeightToken(tok: string): { weight: number; link: string } | null {
  const m = WEIGHT_TOKEN_RE.exec(tok)
  if (!m) return null
  if (m[2] !== undefined) return { weight: Number(m[2]), link: m[1] ?? '' }
  if (m[3] !== undefined) return { weight: Number(m[3]), link: m[4] ?? '' }
  return null
}

/**
 * True when a line is a valid standalone agent micro-markup directive (#u/#m/#a),
 * matching `backend/backend/chatmarkup_core.py::_parse_command_line`.
 */
export function isMarkupLine(line: string): boolean {
  const m = CMD_LINE_RE.exec(line)
  if (!m) return false
  const side = m[1]!
  const inner = m[2]!.trim()
  if (!inner) return false
  const parts = inner.split(';').map((p) => p.trim())
  if (parts.some((p) => !p)) return false

  let idx = 0
  if (side === 'm' && parts.length >= 2 && !parseWeightToken(parts[0]!)) {
    if (!MSG_ID_RE.test(parts[0]!)) return false
    idx = 1
  }

  const wt = parseWeightToken(parts[idx]!)
  if (!wt) return false
  const selTokens = parts.slice(idx + 1)
  if (wt.weight === 0 && selTokens.length > 0) return false

  for (const tok of selTokens) {
    const numsRaw = tok.split(',').map((x) => x.trim())
    if ((numsRaw.length !== 1 && numsRaw.length !== 2 && numsRaw.length !== 3) || numsRaw.some((x) => !INT_RE.test(x))) {
      return false
    }
    const nums = numsRaw.map(Number)
    if (nums.some((n) => !Number.isSafeInteger(n))) return false
    if ((nums.length === 1 || nums.length === 3) && nums[0]! < 1) return false
  }
  return true
}

/**
 * Strip standalone `#u(...)`, `#m(...)`, `#a(...)` micro-markup lines from an
 * agent reply outside fenced code blocks (` ``` ` / `~~~`). Never call on user
 * messages: operator copy-paste must remain untouched.
 */
export function stripChatMarkup(agentText: string): string {
  if (!agentText || !agentText.includes('#')) return agentText
  const lines = agentText.split('\n')
  const kept: string[] = []
  let fenceChar = ''
  let fenceLen = 0
  let strippedAny = false

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]!
    const fm = FENCE_OPEN_RE.exec(line)
    if (fm) {
      const marker = fm[1]!
      const rest = fm[2]!
      if (!fenceChar) {
        if (marker[0] === '~' || !rest.includes('`')) {
          fenceChar = marker[0]!
          fenceLen = marker.length
        }
      } else if (marker[0] === fenceChar && marker.length >= fenceLen && !rest.trim()) {
        fenceChar = ''
        fenceLen = 0
      }
      kept.push(line)
      continue
    }
    if (!fenceChar && isMarkupLine(line)) {
      strippedAny = true
      continue
    }
    kept.push(line)
  }

  if (!strippedAny) return agentText
  // Trim blank lines left solely by stripped header/footer markup lines.
  let start = 0
  let end = kept.length
  while (start < end && kept[start]!.trim() === '') start += 1
  while (end > start && kept[end - 1]!.trim() === '') end -= 1
  return kept.slice(start, end).join('\n')
}

export function isExpandedWork(item: ExpandedItemView | undefined): item is ExpandedWorkView {
  return Boolean(item && ('where' in item || 'findings' in item))
}

/** Format sorted turn numbers compactly: [38, 39, 40, 42] -> "38–40, 42". */
export function formatTurnsRange(turns: number[]): string {
  const uniq = [...new Set(turns.filter((n) => Number.isSafeInteger(n) && n > 0))].sort((a, b) => a - b)
  if (uniq.length === 0) return ''
  const parts: string[] = []
  let runStart = uniq[0]!
  let prev = uniq[0]!
  for (let i = 1; i < uniq.length; i += 1) {
    const n = uniq[i]!
    if (n === prev + 1) {
      prev = n
    } else {
      parts.push(runStart === prev ? `${runStart}` : `${runStart}–${prev}`)
      runStart = n
      prev = n
    }
  }
  parts.push(runStart === prev ? `${runStart}` : `${runStart}–${prev}`)
  return parts.join(', ')
}

/** Parse operator turns string ("38-40, 42" or "38–40 42") into sorted unique safe positive integers, or null on invalid input. */
export function parseTurnsInput(raw: string): number[] | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const out = new Set<number>()
  for (const token of trimmed.split(/[\s,;]+/).filter(Boolean)) {
    const range = /^(\d+)[-–](\d+)$/.exec(token)
    if (range) {
      const a = Number(range[1])
      const b = Number(range[2])
      if (
        !Number.isSafeInteger(a)
        || !Number.isSafeInteger(b)
        || !Number.isSafeInteger(b + 1)
        || a < 1
        || b < a
        || b - a > 500
      ) return null
      for (let n = a; n <= b; n += 1) out.add(n)
      continue
    }
    if (/^\d+$/.test(token)) {
      const n = Number(token)
      if (!Number.isSafeInteger(n) || n < 1) return null
      out.add(n)
      continue
    }
    return null
  }
  return out.size > 0 ? [...out].sort((a, b) => a - b) : null
}

/** Parse comma/space separated IDs with an expected prefix ("tk_" or "cr_"). */
export function parsePrefixedIds(raw: string, prefix: 'tk_' | 'cr_'): { ids: string[]; invalid: string[] } {
  const tokens = raw.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean)
  const ids: string[] = []
  const invalid: string[] = []
  const seen = new Set<string>()
  for (const tok of tokens) {
    if (!tok.startsWith(prefix) || tok.length <= prefix.length) {
      invalid.push(tok)
    } else if (!seen.has(tok)) {
      seen.add(tok)
      ids.push(tok)
    }
  }
  return { ids, invalid }
}

export type InheritedSpecErrorCode = 'empty' | 'invalid_chat' | 'invalid_turn' | 'conflicting_duplicate'

export interface ParsedInheritedSpec {
  parents: Array<{ chat: string; up_to_turn?: number }>
  error: InheritedSpecErrorCode | null
  invalidToken?: string
}

/** Parse "<chat>" or "<chat>:<turn>" (space/comma separated) for inherited_from input. */
export function parseInheritedSpec(raw: string): ParsedInheritedSpec {
  const tokens = raw.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean)
  if (tokens.length === 0) {
    return { parents: [], error: 'empty' }
  }
  const parents: Array<{ chat: string; up_to_turn?: number }> = []
  const seenTurn = new Map<string, number | undefined>()

  for (const tok of tokens) {
    let chat = tok
    let upToTurn: number | undefined
    if (tok.includes(':')) {
      const parts = tok.split(':')
      if (parts.length !== 2) {
        return { parents: [], error: 'invalid_turn', invalidToken: tok }
      }
      chat = parts[0]!.trim()
      const turnPart = parts[1]!.trim()
      if (!chat || !AGENT_ID_RE.test(chat) || chat.includes('..')) {
        return { parents: [], error: 'invalid_chat', invalidToken: tok }
      }
      if (!/^\d+$/.test(turnPart)) {
        return { parents: [], error: 'invalid_turn', invalidToken: tok }
      }
      const parsedTurn = Number(turnPart)
      if (!Number.isSafeInteger(parsedTurn) || parsedTurn < 1) {
        return { parents: [], error: 'invalid_turn', invalidToken: tok }
      }
      upToTurn = parsedTurn
    } else if (!AGENT_ID_RE.test(chat) || chat.includes('..')) {
      return { parents: [], error: 'invalid_chat', invalidToken: tok }
    }

    if (seenTurn.has(chat)) {
      if (seenTurn.get(chat) !== upToTurn) {
        return { parents: [], error: 'conflicting_duplicate', invalidToken: chat }
      }
      continue
    }
    seenTurn.set(chat, upToTurn)
    parents.push(upToTurn === undefined ? { chat } : { chat, up_to_turn: upToTurn })
  }

  return { parents, error: null }
}

/** Resolve active displayed weight for a fragment (manual override wins over computed weight). */
export function effectiveFragmentWeight(fragment: Pick<ChatFragmentView, 'weight_override' | 'memory_weight' | 'importance_effective' | 'importance'>): {
  weight: number
  overridden: boolean
} {
  if (typeof fragment.weight_override === 'number') {
    return { weight: fragment.weight_override, overridden: true }
  }
  return {
    weight: fragment.memory_weight ?? fragment.importance_effective ?? fragment.importance,
    overridden: false,
  }
}

export function buildChatMemoryUrl(
  agentId: string,
  project: string,
  opts: { depth?: MemoryDepth; topic?: string; fragment?: string; expand?: string[]; includeMarkup?: boolean } = {},
): string {
  const qs = new URLSearchParams()
  if (project) qs.set('project', project)
  if (opts.depth) qs.set('depth', opts.depth)
  if (opts.topic) qs.set('topic', opts.topic)
  if (opts.fragment) qs.set('fragment', opts.fragment)
  if (opts.expand && opts.expand.length > 0) qs.set('expand', opts.expand.join(','))
  if (opts.includeMarkup) qs.set('include_markup', '1')
  const tail = qs.toString()
  return `/api/chats/${encodeURIComponent(agentId)}/memory${tail ? `?${tail}` : ''}`
}

export const PROJECT_MEMORY_QUERY_KEY = ['projects', 'memory'] as const

export function normalizeChatMemory(raw: Partial<ChatMemoryResponse> | null | undefined, agentId: string, project: string): ChatMemoryResponse {
  const cov = raw?.coverage
  return {
    project: raw?.project ?? project,
    agent_id: raw?.agent_id ?? agentId,
    state: raw?.state,
    coverage: {
      total_turns: Number(cov?.total_turns ?? 0),
      unmarked_turns: Array.isArray(cov?.unmarked_turns) ? cov.unmarked_turns : [],
      unfragmented_turns: Array.isArray(cov?.unfragmented_turns) ? cov.unfragmented_turns : [],
      skipped_turns: Array.isArray(cov?.skipped_turns) ? cov.skipped_turns : [],
    },
    topics: Array.isArray(raw?.topics) ? raw.topics : [],
    fragments: Array.isArray(raw?.fragments) ? raw.fragments : [],
    expanded: raw?.expanded && typeof raw.expanded === 'object' ? raw.expanded : {},
    markup_by_turn: raw?.markup_by_turn,
  }
}

export function modeToEnabled(mode: string): boolean | null {
  if (mode === 'on') return true
  if (mode === 'off') return false
  return null
}

export async function setChatMemoryMode(
  agentId: string,
  enabled: boolean | null,
  project?: string,
): Promise<{ project: string; agent_id: string; state: ChatMemoryStateView }> {
  return postJson<{ project: string; agent_id: string; state: ChatMemoryStateView }>(
    `/api/chats/${encodeURIComponent(agentId)}/memory/mode`,
    { enabled, ...(project ? { project } : {}) },
  )
}

export async function fetchProjectMemory(project: string, signal?: AbortSignal): Promise<ProjectMemoryRow> {
  return getJson<ProjectMemoryRow>(`/api/projects/${encodeURIComponent(project)}/memory`, signal)
}

export async function fetchProjectsMemoryOverview(signal?: AbortSignal): Promise<ProjectsMemoryOverview> {
  return getJson<ProjectsMemoryOverview>('/api/projects/memory', signal)
}

export async function setProjectMemoryMode(project: string, enabled: boolean | null): Promise<ProjectMemoryRow> {
  return postJson<ProjectMemoryRow>(`/api/projects/${encodeURIComponent(project)}/memory`, { enabled })
}

export async function fetchChatMemory(
  agentId: string,
  project: string,
  opts: { depth?: MemoryDepth; topic?: string; fragment?: string; expand?: string[]; includeMarkup?: boolean } = {},
  signal?: AbortSignal,
): Promise<ChatMemoryResponse> {
  const raw = await getJson<Partial<ChatMemoryResponse>>(buildChatMemoryUrl(agentId, project, opts), signal)
  return normalizeChatMemory(raw, agentId, project)
}

export function buildChatLineageUrl(agentId: string, project: string): string {
  const qs = project ? `?project=${encodeURIComponent(project)}` : ''
  return `/api/chats/${encodeURIComponent(agentId)}/memory/lineage${qs}`
}

export function normalizeChatLineage(
  raw: Partial<ChatLineageResponse> | null | undefined,
  agentId: string,
  project: string,
): ChatLineageResponse {
  const doc = raw?.lineage
  const inheritedFrom = Array.isArray(doc?.inherited_from)
    ? doc.inherited_from.filter((item): item is ChatLineageParent => Boolean(item && typeof item.chat === 'string'))
    : []
  const cutoffsRaw = raw?.effective_cutoffs
  const effectiveCutoffs: Record<string, number> = {}
  if (cutoffsRaw && typeof cutoffsRaw === 'object') {
    for (const [k, v] of Object.entries(cutoffsRaw)) {
      if (typeof v === 'number' && Number.isSafeInteger(v) && v > 0) {
        effectiveCutoffs[k] = v
      }
    }
  }
  return {
    project: raw?.project ?? project,
    agent_id: raw?.agent_id ?? agentId,
    lineage: {
      snapshot_id: typeof doc?.snapshot_id === 'number' ? doc.snapshot_id : 0,
      inherited_from: inheritedFrom,
      suppressed_auto_forks: Array.isArray(doc?.suppressed_auto_forks) ? doc.suppressed_auto_forks : [],
    },
    effective_cutoffs: effectiveCutoffs,
    ancestor_order: Array.isArray(raw?.ancestor_order) ? raw.ancestor_order.filter((x): x is string => typeof x === 'string') : [],
  }
}

async function patchJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
  const text = await res.text().catch(() => '')
  let data: unknown = text
  try { data = JSON.parse(text) } catch { /* plain text error */ }
  if (!res.ok) {
    const detail = typeof data === 'object' && data !== null && 'detail' in data && typeof (data as { detail?: unknown }).detail === 'string'
      ? (data as { detail: string }).detail
      : `${path} answered ${res.status}`
    throw new ApiError(detail, res.status, data)
  }
  return data as T
}

export async function fetchChatLineage(
  agentId: string,
  project: string,
  signal?: AbortSignal,
): Promise<ChatLineageResponse> {
  const raw = await getJson<Partial<ChatLineageResponse>>(buildChatLineageUrl(agentId, project), signal)
  return normalizeChatLineage(raw, agentId, project)
}

export async function patchChatLineage(
  agentId: string,
  project: string,
  inheritedFrom: ChatLineageParent[],
  signal?: AbortSignal,
): Promise<ChatLineageResponse> {
  const sanitized = inheritedFrom.map(({ chat, up_to_turn }) =>
    typeof up_to_turn === 'number' ? { chat, up_to_turn } : { chat },
  )
  const raw = await patchJson<Partial<ChatLineageResponse>>(
    buildChatLineageUrl(agentId, project),
    { inherited_from: sanitized },
    signal,
  )
  return normalizeChatLineage(raw, agentId, project)
}

export async function patchChatFragment(
  agentId: string,
  fragmentId: string,
  project: string,
  body: FragmentPatchBody,
  signal?: AbortSignal,
): Promise<ChatFragmentView> {
  const qs = project ? `?project=${encodeURIComponent(project)}` : ''
  const path = `/api/chats/${encodeURIComponent(agentId)}/memory/fragments/${encodeURIComponent(fragmentId)}${qs}`
  return patchJson<ChatFragmentView>(path, body, signal)
}
