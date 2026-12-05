/**
 * «Close unneeded…» (tk_62ac0568): the window's terminals, the most
 * unneeded first, to close or put to sleep several at once. Pure, with its
 * world passed in (`CloseDeps`); tested in closeList.test.ts.
 *
 * The order, one rule per group (`classify`; within a group the terminal
 * used longest ago comes first):
 *
 * 1. Empty: a bare shell — the server says `state: 'shell'`, the program
 *    in front is a shell (bash, zsh, sh, fish …: termlib.SHELLS) and the
 *    shell's process has no child at all (`idle_shell`: a script run from
 *    it shows as bash in front, so the program alone is not enough) — not a
 *    server tab, with nothing typed in its input line. An agent link does
 *    not matter: at its shell the agent is not running there. This is what
 *    a reboot leaves. The input line is the cursor's line and column
 *    (GET …/input-line, tmux only): empty when nothing follows the first
 *    prompt sign ($ # % > ❯, the signs termlib.wait_for_prompt waits for)
 *    and its space, and the cursor stands after it; a continuation prompt
 *    («>», «quote>» …) is typed, and so is a line that continues a wrapped
 *    input. A prompt with none of these signs never reads as empty: its
 *    shells rank as in use (or stale), never ticked — a known limit, kept
 *    on the safe side. No terminal field holds the typed text;
 *    `last_input` is only when a key went in.
 * 2. Ended (the terminal is dead), then stale: a shell whose input line
 *    could not be read and that was not opened or used for STALE_DAYS.
 * 3. Asleep: an agent tab put to sleep; the Agents page resumes it.
 * 4. In use, last and marked with a warning: an agent, a server or any
 *    other program in front, a command running under the shell, something
 *    typed, or a shell whose input line could not be read (recently used)
 *    or whose program is not known.
 *
 * Only groups 1 and 2's ended ones are ticked by default (`defaultPick`),
 * and not an ended one the restore offer still holds.
 *
 * Acting (`runClose`), one terminal at a time:
 * - each is re-checked first (`recheck`, a fresh read); one whose `key`
 *   changed since the confirm is skipped — «now in use» when it became
 *   busy — and no request is sent for it (the page reads the input line
 *   and `idle_shell` afresh for it);
 * - the request goes through the window's own close or sleep path;
 * - the result is read back, not assumed: the terminal list is polled until
 *   the terminal is gone (closed) or asleep, or VERIFY_MS passed (failed).
 */

import { t, tn } from '../../../../i18n/scope/aqua'
import type { TerminalLimitSession } from '../../../../lib/terminalLimit'
import { isAsleep, roleOf, shownOf, type AquaSession, type Shown, type TerminalCloseState } from '../model'
import { AGENT_NAME, type AgentCmd } from '../tabs/Plus'

export const STALE_DAYS = 3
export const VERIFY_MS = 5_000
export const POLL_MS = 500
const DAY = 86400

/** termlib.SHELLS: a program that is the shell itself. */
export const SHELLS = new Set(['bash', 'zsh', 'sh', 'fish', 'dash', 'ksh', 'tmux', 'login', 'pwsh', 'powershell', 'cmd'])
/** termlib.AGENT_PROGRAMS. */
const AGENTS = new Set(['claude', 'codex', 'opencode', 'aider', 'gemini'])
const PROMPT_SIGNS = ['$', '#', '%', '>', '❯']

export type Input = 'empty' | 'typed' | 'unknown'
export type Tier = 'empty' | 'ended' | 'stale' | 'asleep' | 'busy'
const ORDER: Record<Tier, number> = { empty: 0, ended: 1, stale: 2, asleep: 3, busy: 4 }

/** What the page knows of one terminal: its row, its tab's title and workspace, the limit panel's row, its input line. */
export interface CloseSource {
  s: AquaSession
  title: string
  ws: string
  wsName: string
  seen?: TerminalLimitSession
  input: Input
  /** The shell's process has no child (the server's `idle_shell`, read fresh with the input line). */
  idle: boolean
}

export interface Candidate {
  id: string
  title: string
  project: string
  ws: string
  wsName: string
  tier: Tier
  /** What it is: empty shell, agent X, server, program Y … */
  what: string
  /** Why it is ranked there. */
  reason: string
  /** In use: never ticked by default, a warning on the row and in the confirm. */
  warn: boolean
  /** Epoch seconds. */
  lastAction: number | null
  lastUse: number | null
  memory: number | null
  shown: Shown
  /** An agent tab that can go to sleep. */
  sleepable: boolean
  /** What must not change between the confirm and the action. */
  key: string
  expected: TerminalCloseState
}

const base = (program: string | undefined) => (program ?? '').split(/[\\/]/).pop()?.replace(/\.exe$/i, '').replace(/^-/, '') ?? ''

/** The cursor's line as GET …/input-line reads it. */
export interface InputLine { readable: boolean; line: string; x: number; idle_shell?: boolean; wrapped?: boolean }

/** A continuation prompt: «>» alone (bash PS2), or zsh's «quote>», «heredoc>», «for dquote>». */
const CONTINUATION = /^[a-z ]*>$/

/** The input line at the cursor: empty when nothing follows the first prompt sign and its space, and the cursor is past it. */
export function inputOf(r: InputLine | null | undefined): Input {
  if (!r?.readable) return 'unknown'
  // The line continues a wrapped long input: something is typed.
  if (r.wrapped) return 'typed'
  const line = r.line.trimEnd()
  if (!line) return 'unknown'
  let at = -1
  for (let i = 0; i < line.length; i++) {
    if (PROMPT_SIGNS.includes(line[i]!) && (i + 1 === line.length || line[i + 1] === ' ')) { at = i; break }
  }
  if (at < 0) return 'typed'
  if (CONTINUATION.test(line.slice(0, at + 1).trim())) return 'typed'
  if (line.slice(at + 1).trim()) return 'typed'
  return r.x >= at + 1 ? 'empty' : 'typed'
}

/** Whether the page should read this terminal's input line: a live shell tab at its prompt (never a server). */
export const wantsInput = (s: AquaSession) => !isAsleep(s) && s.state === 'shell' && SHELLS.has(base(s.program)) && s.backend === 'tmux' && roleOf(s) !== 'server'

function agentName(s: AquaSession): string {
  for (const raw of [s.program, (s.command ?? '').trim().split(/\s+/)[0]]) {
    const n = base(raw)
    if (n in AGENT_NAME) return AGENT_NAME[n as AgentCmd]
    if (AGENTS.has(n)) return n
  }
  return s.agent_id || t('unknown')
}

export function classify(c: CloseSource, now: number): Candidate {
  const { s, seen } = c
  const program = base(s.program)
  const asleep = isAsleep(s)
  const lastAction = seen?.last_activity ?? (s.last_output || null)
  const lastUse = Math.max(seen?.last_opened ?? 0, lastAction ?? 0) || (Date.parse(s.created) / 1000 || null)
  const idleDays = lastUse ? Math.floor((now - lastUse) / DAY) : null
  let tier: Tier
  let code: string
  let what: string
  let reason: string
  if (asleep) {
    tier = 'asleep'; code = 'asleep'
    what = s.agent_id ? t('agent {name}', { name: agentName(s) }) : t('shell')
    reason = s.agent_id ? t('asleep: resumable') : t('asleep')
  } else if (s.state === 'ended') {
    tier = 'ended'; code = 'ended'; what = t('ended terminal'); reason = t('ended')
  } else if (s.state === 'unknown') {
    tier = 'busy'; code = 'unknown'; what = t('terminal'); reason = t('program in front not known')
  } else if (s.state === 'shell' && SHELLS.has(program) && roleOf(s) === 'server') {
    // A server tab is never empty: its script may run under the shell.
    tier = 'busy'; code = 'server'; what = t('server'); reason = c.idle ? t('server at its prompt') : t('server running')
  } else if (s.state === 'shell' && SHELLS.has(program)) {
    const empty = c.input === 'empty' && c.idle
    what = empty ? t('empty shell') : t('shell')
    if (empty) { tier = 'empty'; code = 'empty'; reason = t('empty shell') }
    else if (!c.idle) { tier = 'busy'; code = 'child'; reason = t('a command is running') }
    else if (c.input === 'typed') { tier = 'busy'; code = 'typed'; reason = t('something is typed') }
    else if (idleDays != null && idleDays >= STALE_DAYS) { tier = 'stale'; code = 'stale'; reason = tn(idleDays, 'not opened for {n} day', 'not opened for {n} days') }
    else { tier = 'busy'; code = 'unread'; reason = t('input line not read') }
  } else {
    tier = 'busy'
    if (roleOf(s) === 'server') { code = 'server'; what = t('server'); reason = t('server running') }
    else if (AGENTS.has(program) || (s.agent_id && s.state !== 'running' && s.state !== 'shell')) {
      code = 'agent'; what = t('agent {name}', { name: agentName(s) }); reason = t('agent running')
    } else if (program) { code = 'program'; what = t('program {name}', { name: program }); reason = t('{name} running', { name: program }) }
    else { code = 'unknown'; what = t('terminal'); reason = t('program in front not known') }
  }
  return {
    id: s.id, title: c.title, project: s.project, ws: c.ws, wsName: c.wsName, tier, what, reason, warn: tier === 'busy',
    lastAction, lastUse, memory: seen?.memory_bytes ?? null, shown: shownOf(s),
    sleepable: !!s.agent_id && !asleep && s.state !== 'ended' && roleOf(s) !== 'server',
    key: `${tier}|${code}|${what}|${s.program}|${s.agent_id}`,
    expected: { state: s.state, program: s.program, agent_id: s.agent_id, idle_shell: c.idle },
  }
}

export interface CloseFilter { scope: 'here' | 'all'; ws: string; query: string }

/** The rows shown, the most unneeded first. */
export function arrangeClose(rows: Candidate[], f: CloseFilter): Candidate[] {
  const q = f.query.trim().toLowerCase()
  return rows
    .filter((c) => (f.scope === 'all' || c.ws === f.ws)
      && (!q || [c.title, c.project, c.what, c.reason, c.id].some((x) => x.toLowerCase().includes(q))))
    .sort((a, b) => ORDER[a.tier] - ORDER[b.tier] || (a.lastUse ?? 0) - (b.lastUse ?? 0) || a.id.localeCompare(b.id))
}

/**
 * The rows ticked by default and by «Select all shown»: the empty and the
 * ended ones — not an ended one the restore offer still holds (`restoring`):
 * closing it drops it from «Restore terminals».
 */
export const defaultPick = (rows: Candidate[], restoring: ReadonlySet<string> = new Set()) =>
  rows.filter((c) => c.tier === 'empty' || (c.tier === 'ended' && !restoring.has(c.id))).map((c) => c.id)

export type CloseResult =
  | { state: 'working' }
  | { state: 'closed'; reason?: string }
  | { state: 'asleep' }
  | { state: 'skipped'; reason: string }
  | { state: 'failed'; reason: string }

export interface CloseDeps {
  /** The terminal as it is now, ranked again; null when it is gone. */
  recheck: (id: string) => Promise<Candidate | null>
  /** The window's close path; the error, or null. */
  close: (id: string, expected: TerminalCloseState) => Promise<string | null>
  /** The window's sleep path; the error, or null. */
  sleep: (id: string) => Promise<string | null>
  sessions: () => Promise<AquaSession[]>
  wait: (ms: number) => Promise<void>
  now: () => number
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))

async function readBack(id: string, action: 'close' | 'sleep', deps: CloseDeps): Promise<CloseResult> {
  const until = deps.now() + VERIFY_MS
  for (;;) {
    const rows = await deps.sessions().catch(() => null)
    if (rows) {
      const row = rows.find((x) => x.id === id)
      if (action === 'close' && !row) return { state: 'closed' }
      if (action === 'sleep' && row && isAsleep(row)) return { state: 'asleep' }
    }
    if (deps.now() >= until) break
    await deps.wait(POLL_MS)
  }
  const n = Math.round(VERIFY_MS / 1000)
  return { state: 'failed', reason: action === 'close' ? t('still open after {n} s', { n }) : t('not asleep after {n} s', { n }) }
}

export async function runClose(action: 'close' | 'sleep', confirmed: Candidate[], deps: CloseDeps, onResult: (id: string, r: CloseResult) => void): Promise<void> {
  for (const c of confirmed) {
    onResult(c.id, { state: 'working' })
    let now: Candidate | null
    try {
      now = await deps.recheck(c.id)
    } catch (e) {
      onResult(c.id, { state: 'failed', reason: t('could not re-check: {error}', { error: message(e) }) })
      continue
    }
    if (!now) {
      onResult(c.id, action === 'close' ? { state: 'closed', reason: t('already gone') } : { state: 'failed', reason: t('the terminal is gone') })
      continue
    }
    if (now.key !== c.key) {
      onResult(c.id, { state: 'skipped', reason: now.warn && !c.warn ? t('now in use') : t('changed since the confirm') })
      continue
    }
    const result = action === 'close' ? deps.close(c.id, now.expected) : deps.sleep(c.id)
    const error = await result.catch(message)
    onResult(c.id, error ? { state: 'failed', reason: error } : await readBack(c.id, action, deps))
  }
}
