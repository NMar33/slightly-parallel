/**
 * One task opener per notes surface, the way a table or a stage holds one
 * useTaskOpener: every tk_ chip under it asks the same opener, so the last
 * chip clicked wins and only its window is drawn, whatever order the reads
 * answer in. The note envs (Notes page, task window, message menu, design
 * round) mount it; a chip outside one uses an opener of its own.
 */

import { createContext, useCallback, useContext, useRef, useState, type ReactNode, type SyntheticEvent } from 'react'
import { createPortal } from 'react-dom'

import { useTaskOpener } from '../../agents/parts'

type OpenTask = (id: string, project: string) => void

const Ctx = createContext<OpenTask | null>(null)

/** A surface with a task window of its own (the Control Center, the task window's stack) names its opener here. */
export const SurfaceTaskOpener = Ctx.Provider

/**
 * The task window drawn on document.body: the task editor mounts in place,
 * and a chip sits inside a <p>, where a dialog's <div> may not. React still
 * bubbles a portal's events through the tree, so its clicks stop here,
 * before a row or tile around the chip.
 */
const stop = (ev: SyntheticEvent) => ev.stopPropagation()
export function Contained({ children }: { children: ReactNode }) {
  return createPortal(<div className="contents" onClick={stop}>{children}</div>, document.body)
}

export function TaskOpenerProvider({ children }: { children: ReactNode }) {
  const [project, setProject] = useState('')
  const { open, modal } = useTaskOpener(project)
  const latest = useRef(open)
  latest.current = open
  const go = useCallback<OpenTask>((id, p) => { setProject(p); latest.current(id) }, [])
  // Inside a surface that already has its opener (a note read in the task window's stack), that one opens the task.
  const outer = useContext(Ctx)
  if (outer) return <>{children}</>
  return <Ctx.Provider value={go}>{children}{modal && <Contained>{modal}</Contained>}</Ctx.Provider>
}

/** The surface's opener, or null outside one. */
export function useSurfaceTaskOpener(): OpenTask | null {
  return useContext(Ctx)
}
