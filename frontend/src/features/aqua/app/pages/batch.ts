/**
 * Resume several chats from the «Agents» tab (tk_9eaeace2). Pure, with its
 * world passed in (`BatchDeps`); tested in batch.test.ts.
 *
 * - At most CONCURRENCY at a time, never all at once: a burst of new
 *   shells loses typed commands (the operator's .bashrc asks for sudo and
 *   swallows input, tk_3a7534d8).
 * - Each opens in its own new tab through the single Resume's path (POST a
 *   `resume` terminal with the confirmed folder and revision). Right before
 *   each launch the live tabs are read again (`guarded`): a chat a tab took
 *   over meanwhile (from the dashboard, another batch) is skipped, so no
 *   chat runs twice.
 * - The result is verified, not assumed: the terminal list is polled until
 *   the tab's program is the agent's CLI and the tab is not at its shell
 *   («started»; an npm Codex shows `node` in front, accepted when the tab
 *   is linked to this agent and busy or waiting), the terminal ended, or
 *   TIMEOUT_MS passed. A tab whose program is sudo at the end asked for a
 *   password (the command was most likely swallowed); one still at its
 *   shell failed.
 * - A cancel stops the chats not launched yet; those in flight finish.
 */

import { t } from '../../../../i18n/scope/aqua'
import type { AgentCmd } from '../tabs/Plus'

export const CONCURRENCY = 2
export const TIMEOUT_MS = 20_000
export const POLL_MS = 1_000

/** A program that asks the operator for input before the agent can start. */
const PROMPTS = new Set(['sudo', 'su', 'doas', 'ssh', 'passwd'])

export type ResumeCmd = AgentCmd | 'agy'

export interface ResumePreview { cwd: string; command?: string; resume_revision: string }
export interface Launch { agent: string; cmd: ResumeCmd; preview: ResumePreview }
export interface SessionRow { id: string; state: string; program?: string; agent_id?: string }

export type BatchResult =
  | { state: 'starting' }
  | { state: 'started' }
  | { state: 'waiting'; reason: string }
  | { state: 'failed'; reason: string }
  | { state: 'skipped'; reason: string }
  | { state: 'cancelled' }

export type Opened = { sid: string } | { error: string } | { skipped: string }

/** `open`, after a fresh look at the live tabs: a chat a tab holds now is skipped. */
export function guarded(open: (l: Launch) => Promise<Opened>, heldBy: (agent: string) => Promise<string | null>) {
  return async (l: Launch): Promise<Opened> => {
    const tab = await heldBy(l.agent)
    return tab ? { skipped: tab } : open(l)
  }
}

export interface BatchDeps {
  /** Open the chat's resume terminal; its id, why it did not open, or the tab that already holds it. */
  open: (l: Launch) => Promise<Opened>
  sessions: () => Promise<SessionRow[]>
  sleep: (ms: number) => Promise<void>
  now: () => number
}

const name = (program: string | undefined) => (program ?? '').split(/[\\/]/).pop()?.replace(/\.exe$/i, '').replace(/^-/, '') ?? ''

/** The verdict on a tab now: started, ended, or null while it is still to be seen. */
export function verdict(s: SessionRow, cmd: ResumeCmd, agent: string): BatchResult | null {
  if (s.state === 'ended') return { state: 'failed', reason: t('the terminal ended') }
  const program = name(s.program)
  if (s.state !== 'shell' && (program === cmd || (cmd === 'agy' && program.startsWith('agy.')))) return { state: 'started' }
  // An npm-installed agent runs under node: trust the tab's link to this chat.
  if (program === 'node' && s.agent_id === agent && ['working', 'waiting', 'running'].includes(s.state)) return { state: 'started' }
  return null
}

async function watch(sid: string, cmd: ResumeCmd, agent: string, deps: BatchDeps): Promise<BatchResult> {
  const until = deps.now() + TIMEOUT_MS
  let last: SessionRow | undefined
  for (;;) {
    const rows = await deps.sessions().catch(() => null)
    const row = rows?.find((x) => x.id === sid)
    if (row) {
      last = row
      const v = verdict(row, cmd, agent)
      if (v) return v
    }
    if (deps.now() >= until) break
    await deps.sleep(POLL_MS)
  }
  const seconds = Math.round(TIMEOUT_MS / 1000)
  if (!last) return { state: 'failed', reason: t('the tab did not appear in {n} s', { n: seconds }) }
  if (PROMPTS.has(name(last.program))) return { state: 'waiting', reason: name(last.program) }
  if (last.state === 'shell') return { state: 'failed', reason: t('the tab is still at its shell after {n} s: the command may have been lost', { n: seconds }) }
  return { state: 'failed', reason: t('{program} is in front, not the agent, after {n} s', { program: name(last.program) || '?', n: seconds }) }
}

export async function runBatch(items: Launch[], deps: BatchDeps, onResult: (agent: string, r: BatchResult) => void, run: { cancelled: boolean }): Promise<void> {
  const queue = [...items]
  const worker = async () => {
    for (let l = queue.shift(); l; l = queue.shift()) {
      if (run.cancelled) { onResult(l.agent, { state: 'cancelled' }); continue }
      onResult(l.agent, { state: 'starting' })
      const opened = await deps.open(l).catch((e: unknown) => ({ error: e instanceof Error ? e.message : String(e) }))
      if ('error' in opened) { onResult(l.agent, { state: 'failed', reason: opened.error }); continue }
      if ('skipped' in opened) { onResult(l.agent, { state: 'skipped', reason: opened.skipped }); continue }
      onResult(l.agent, await watch(opened.sid, l.cmd, l.agent, deps))
    }
  }
  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, items.length) }, worker))
}
