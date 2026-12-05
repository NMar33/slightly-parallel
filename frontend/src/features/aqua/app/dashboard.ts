import { createContext, useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { openDashboardRecord } from './bridge'

const SIDE_KEY = 'sp-aqua-window-side'

declare global {
  interface Window {
    __spDashboardRecord?: string
  }
}

export const DashboardRecord = createContext<((id: string) => boolean) | null>(null)

function recordPath(id: unknown): string {
  if (typeof id !== 'string' || id.length !== 11) return ''
  if (/^tk_[0-9a-f]{8}$/.test(id)) return `/kanban?task=${id}`
  if (/^nt_[0-9a-f]{8}$/.test(id)) return `/notes?note=${id}`
  return ''
}

type WindowSide = 'terminal' | 'dashboard' | 'handovers'

export function useDashboard(enabled: boolean, handoversEnabled = false) {
  const [side, setSide] = useState<WindowSide>(() => {
    try {
      const saved = localStorage.getItem(SIDE_KEY)
      if ((enabled && saved === 'dashboard') || (handoversEnabled && saved === 'handovers')) return saved
    } catch { /* storage is optional */ }
    return 'terminal'
  })

  const change = useCallback((value: WindowSide) => {
    setSide(value)
    try { localStorage.setItem(SIDE_KEY, value) } catch { /* storage is optional */ }
  }, [])
  const show = useCallback((dashboard: boolean) => change(dashboard ? 'dashboard' : 'terminal'), [change])

  const openRecord = useCallback((id: string) => {
    if (!enabled || !recordPath(id)) return false
    openDashboardRecord(id)
    show(true)
    return true
  }, [enabled, show])

  return {
    shown: enabled && side === 'dashboard',
    handovers: handoversEnabled && side === 'handovers',
    show, openRecord,
    showHandovers: () => change('handovers'),
  }
}

/** Native opens route the already loaded dashboard by record ID. */
export function useDashboardRecordNavigation() {
  const navigate = useNavigate()
  useEffect(() => {
    const receive = () => {
      const id = window.__spDashboardRecord
      delete window.__spDashboardRecord
      const path = recordPath(id)
      if (path) void navigate(path)
    }
    window.addEventListener('sp-dashboard-record', receive)
    receive()
    return () => window.removeEventListener('sp-dashboard-record', receive)
  }, [navigate])
}
