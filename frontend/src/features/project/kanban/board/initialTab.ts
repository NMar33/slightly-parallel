/**
 * Which tab the task window opens on, handed over without a shared file:
 * the board writes one session key before it opens a task, and the window
 * reads it. A click on a card's layer dot asks for Review (the task waits
 * on the operator) or Task history; a click on the card itself asks for
 * nothing, so the window opens on Task card.
 */

export const TASK_WINDOW_INITIAL_TAB_KEY = 'sp.taskWindow.initialTab'

export type TaskWindowTab = 'review' | 'history'

export function requestTaskWindowTab(taskId: string, tab: TaskWindowTab): void {
  try {
    sessionStorage.setItem(TASK_WINDOW_INITIAL_TAB_KEY, `${taskId}:${tab}`)
  } catch { /* private mode: the window opens on its default tab */ }
}

/** Drop a request left for this task, so a click on the card opens Task card. */
export function clearTaskWindowTab(taskId: string): void {
  try {
    const asked = sessionStorage.getItem(TASK_WINDOW_INITIAL_TAB_KEY) ?? ''
    if (asked.startsWith(`${taskId}:`)) sessionStorage.removeItem(TASK_WINDOW_INITIAL_TAB_KEY)
  } catch { /* private mode */ }
}
