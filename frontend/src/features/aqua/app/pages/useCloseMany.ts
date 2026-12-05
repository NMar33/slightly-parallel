/**
 * The state of closing or sleeping several terminals (tk_62ac0568), held by
 * the window, not by the «Close unneeded» tab — as useResumeMany is for the
 * Agents tab: a run goes on while the tab is hidden or closed, the tab shows
 * its results when opened again, and a second run cannot start while one
 * runs. A closed or asleep terminal is unticked; a skipped or failed one
 * stays ticked, to retry.
 */

import { useCallback, useRef, useState } from 'react'

import { runClose, type Candidate, type CloseDeps, type CloseResult } from './closeList'

export type CloseAction = 'close' | 'sleep'

export interface CloseMany {
  busy: boolean
  /** Each result with the row as confirmed: a closed terminal leaves the list, its row stays on the page. */
  results: Record<string, { r: CloseResult; c: Candidate }>
  picked: ReadonlySet<string>
  pick: (id: string, on: boolean) => void
  setPicked: (ids: ReadonlySet<string>) => void
  /** Whether the page has ticked its default rows already (once per window). */
  seeded: { current: boolean }
  start: (action: CloseAction, list: Candidate[], recheck: CloseDeps['recheck']) => void
}

export function useCloseMany(deps: Omit<CloseDeps, 'recheck'>): CloseMany {
  const current = useRef(deps)
  current.current = deps
  const [picked, setPicked] = useState<ReadonlySet<string>>(() => new Set())
  const [results, setResults] = useState<CloseMany['results']>({})
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const seeded = useRef(false)
  const pick = useCallback((id: string, on: boolean) => setPicked((s) => {
    const n = new Set(s)
    if (on) n.add(id)
    else n.delete(id)
    return n
  }), [])
  const start = useCallback((action: CloseAction, list: Candidate[], recheck: CloseDeps['recheck']) => {
    if (running.current || !list.length) return
    running.current = true
    setBusy(true)
    setResults((all) => { const n = { ...all }; for (const c of list) delete n[c.id]; return n })
    const byId = new Map(list.map((c) => [c.id, c]))
    // The window's current deps at each step.
    const live: CloseDeps = {
      recheck,
      close: (id, expected) => current.current.close(id, expected), sleep: (id) => current.current.sleep(id),
      sessions: () => current.current.sessions(), wait: (ms) => current.current.wait(ms), now: () => current.current.now(),
    }
    void runClose(action, list, live, (id, r) => {
      setResults((all) => ({ ...all, [id]: { r, c: byId.get(id)! } }))
      if (r.state === 'closed' || r.state === 'asleep') pick(id, false)
    }).finally(() => { running.current = false; setBusy(false) })
  }, [pick])
  return { busy, results, picked, pick, setPicked, seeded, start }
}
