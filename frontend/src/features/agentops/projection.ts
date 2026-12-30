import { useEffect, useReducer, useState } from 'react'
import { useSettingsValues } from '../../lib/settings'
import type { WindowViews } from './windowViews'
import { MODE, useProjectView } from './snapshot'
import { useWindowPref } from '../../lib/uiPrefs'
import { laneOf, type AquaSession, type Group } from '../aqua/app/model'
import type { TeamView } from './view'

type Section = { group?: Group; tabs: AquaSession[]; team?: TeamView }
type Tab = AquaSession & { teamKey?: string }

export const keyOf = (tab: Tab) => tab.teamKey ? JSON.stringify([tab.teamKey, tab.id]) : tab.id

export function counts(team: TeamView) {
  return {
    agents: new Set(team.hubs.flatMap(h => h.members.map(m => m.id))).size,
    vacant: team.hubs.filter(h => !h.members.length && !h.blocked && !h.failures.length).length,
    failed: team.hubs.reduce((n, h) => n + h.failures.length, 0),
  }
}

export function teamSections(teams: TeamView[], tabs: AquaSession[], sessions: AquaSession[]): Section[] {
  const assigned = new Set<string>()
  const sections: Section[] = teams.map(team => {
    const members = new Map(team.hubs.flatMap(h => h.members.map(m => [m.terminal, m.id] as const)))
    const matches = sessions.filter(tab => members.has(tab.id) && members.get(tab.id) === tab.agent_id)
    return {
      team, group: { id: team.id, name: team.name, color: laneOf(team.id) },
      tabs: matches.map(tab => {
        assigned.add(tab.id)
        return { ...tab, teamKey: team.id }
      }),
    }
  })
  return sections.concat(tabs.filter(t => !assigned.has(t.id)).map(tab => ({ tabs: [tab] })))
}

function parse(raw: string | null): Record<string, string> {
  try {
    const entries = JSON.parse(raw ?? '{}')
    return Object.fromEntries(Object.entries(entries).filter(([, value]) => typeof value === 'string')) as Record<string, string>
  } catch { return {} }
}

/** Keep all layout choices on this browser, alongside the existing Aqua window layout. */
export function useTeamStrip(project: string, overview = false) {
  const [watching, watch] = useState(false)
  const { mode, view: data } = useProjectView(project, false, overview || watching)
  const enabled = !!project && data?.enabled === true && data.project === project
  const teams = enabled ? data.teams : []
  const [prefs, save] = useWindowPref('sp-aqua-window-layout-teams', parse, JSON.stringify)
  const key = (kind: string, id = '') => JSON.stringify([project, kind, id])
  const set = (k: string, value: string) => save(old => ({ ...old, [k]: value }))
  const grouped = enabled && prefs[key('mode')] === 'team'
  const active = (sid: string, sections: Section[]) => {
    if (!grouped) return sid
    const possible = sections.flatMap(s => s.team && s.tabs.some(tab => tab.id === sid) ? [s.team] : [])
    const team = possible.find(t => t.id === prefs[key('last', sid)]) ?? possible[0]
    return team ? JSON.stringify([team.id, sid]) : sid
  }
  return {
    watch, mirrors: mode === true, enabled, grouped, teams, active, view: enabled ? data : null,
    mode: (mode: 'group' | 'team') => set(key('mode'), mode),
    collapsed: (id: string) => prefs[key('open', id)] !== 'yes',
    toggle: (id: string) => save(old => {
      const k = key('open', id)
      return { ...old, [k]: old[k] === 'yes' ? 'no' : 'yes' }
    }),
    pick: (tab: Tab) => {
      if (grouped && tab.teamKey) set(key('last', tab.id), tab.teamKey)
    },
    sections: (manual: Section[], tabs: AquaSession[], sessions: AquaSession[]) => grouped ? teamSections(teams, tabs, sessions) : manual,
  }
}

export function useWindowViews(sessions: AquaSession[], loaded: boolean) {
  const enabled = useSettingsValues()?.[MODE] === true
  const [views, setViews] = useState<WindowViews>()
  const [, update] = useReducer((n: number) => n + 1, 0)
  useEffect(() => {
    if (!enabled) { setViews(undefined); return }
    let live = true
    void import('./windowViews').then(({ WindowViews }) => {
      if (live) setViews(new WindowViews(update))
    })
    return () => { live = false }
  }, [enabled])
  useEffect(() => { if (loaded) views?.prune(sessions) }, [views, loaded, sessions])
  return enabled ? views : undefined
}
