/**
 * The state of resuming several chats (tk_9eaeace2), held by the window, not
 * by the «Agents» tab: a batch runs on while the tab is hidden or closed,
 * the tab shows its live results when opened again, and a second batch
 * cannot start while one runs.
 *
 * Ticked chats stay ticked until they started or a tab took them over
 * (skipped); a failed, cancelled or sudo-held one stays, so «Resume
 * selected» retries just those.
 */

import { useCallback, useRef, useState, type MouseEvent } from 'react'

import { runBatch, type BatchDeps, type BatchResult, type Launch, type ResumePreview } from './batch'

export interface ResumeMany {
  preview: (agentId: string) => Promise<ResumePreview>
  /** The confirm counts only a real click (as the single Resume's does); tests pass their own. */
  trusted?: (e: MouseEvent) => boolean
  busy: boolean
  results: Record<string, BatchResult>
  picked: ReadonlySet<string>
  pick: (agentId: string, on: boolean) => void
  setPicked: (ids: ReadonlySet<string>) => void
  start: (items: Launch[]) => void
  cancel: () => void
}

export function useResumeMany(o: { preview: (agentId: string) => Promise<ResumePreview>; deps: BatchDeps; trusted?: (e: MouseEvent) => boolean }): ResumeMany {
  const deps = useRef(o.deps)
  deps.current = o.deps
  const [picked, setPicked] = useState<ReadonlySet<string>>(() => new Set())
  const [results, setResults] = useState<Record<string, BatchResult>>({})
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const run = useRef({ cancelled: false })
  const pick = useCallback((id: string, on: boolean) => setPicked((s) => {
    const n = new Set(s)
    if (on) n.add(id)
    else n.delete(id)
    return n
  }), [])
  const start = useCallback((items: Launch[]) => {
    if (running.current || !items.length) return
    running.current = true
    run.current = { cancelled: false }
    setBusy(true)
    setResults((r) => { const n = { ...r }; for (const x of items) delete n[x.agent]; return n })
    // The window's current deps at each step: they read the live tabs.
    const live: BatchDeps = {
      open: (l) => deps.current.open(l), sessions: () => deps.current.sessions(),
      sleep: (ms) => deps.current.sleep(ms), now: () => deps.current.now(),
    }
    void runBatch(items, live, (agent, r) => {
      setResults((all) => ({ ...all, [agent]: r }))
      if (r.state === 'started' || r.state === 'skipped') pick(agent, false)
    }, run.current).finally(() => { running.current = false; setBusy(false) })
  }, [pick])
  const cancel = useCallback(() => { run.current.cancelled = true }, [])
  return { preview: o.preview, trusted: o.trusted, busy, results, picked, pick, setPicked, start, cancel }
}
