import { ChevronDown, ChevronRight } from 'lucide-react'
import { Button } from '../../components/primitives/Button'
import { TH } from '../../components/ui'
import { t, tc } from '../../i18n/scope/aqua'
import { useWindowPref } from '../../lib/uiPrefs'
import { ContextGauge } from './ContextGauge'
import { fullest } from './contextFacts'
import { basename, placeLabel, replacementLabel, shortKind, shortRef } from './Display'
import type { Focus, Light } from './flow'
import { memberGroups } from './graphData'
import { currentJob, memberPulse, pulseWord, stallOf, STATES, teamPulse, underReview } from './memberState'
import { PulseDot, StallBeacon, type Open } from './TeamNode'
import type { Member, ProjectView, TeamView } from './view'

const distinct = (values: (string | undefined)[]) => [...new Set(values.filter((v): v is string => !!v))]

/** The first value in the row, the count of the others, and all of them in the tooltip. */
function OneOf({ values, full = values }: { values: string[]; full?: string[] }) {
  if (!values.length) return <>—</>
  return <span className="flex gap-4" title={full.join('\n')}><span className="truncate">{values[0]}</span>{values.length > 1 && <span>+{values.length - 1}</span>}</span>
}

interface TableProps {
  team: TeamView; view: ProjectView; open?: Open
  focus?: Focus; light?: Light; select?: (focus: Focus) => void
}

/** One line for each agent, whatever it holds. The name opens its terminal, the row its place in the inspector. */
export function WorkTable({ team, view, open, focus, light, select }: TableProps) {
  const reviewed = underReview(view)
  const hubs = new Map<string, string[]>()
  const sharing = new Map<string, Set<string>>()
  for (const hub of team.hubs) for (const m of hub.members) {
    hubs.set(m.id, [...hubs.get(m.id) ?? [], hub.id])
    if (m.workspaceKind === 'project' && m.workspace) sharing.set(m.workspace, (sharing.get(m.workspace) ?? new Set()).add(m.id))
  }
  const folder = (m: Member, path: string) => {
    const kind = shortKind(m.workspaceKind, sharing.get(path)?.size)
    return (kind ? `[${kind}] ` : '') + basename(path)
  }
  return <div className="overflow-x-auto">
    <table aria-label={t('Who works where')} className="w-full table-fixed min-w-[860px] text-12 tabular text-left">
      <thead className={TH + ' [&_th]:px-8 [&_th]:py-4'}><tr>
        <th className="w-[15%]">{t('Agent')}</th>
        <th className="w-[15%]">{t('Role')} · CLI</th>
        <th className="w-[17%]">{t('Working folder')}</th>
        <th className="w-[13%]">{t('Branch')}</th>
        <th>{t('Current work')}</th>
        <th className="w-[13%]">{t('Status')}</th>
        <th className="w-[112px]">{t('Context')}</th>
      </tr></thead>
      <tbody>{memberGroups(team).map(group => {
        const m = group[0]!
        const own = hubs.get(m.id)!
        const { job, more } = currentJob(group)
        const pulses = team.hubs.flatMap(h => h.members.filter(s => s.id === m.id).map(s => memberPulse(s, h.id, reviewed)))
        const pulse = team.status === 'archived' ? undefined : STATES.find(state => pulses.includes(state))
        const stalled = pulse && group.find(stallOf)
        const placed = group.filter(s => s.workspace)
        const branches = group.map(s => s.overview?.head?.ref ?? s.branch)
        const here = { hubs: own }
        // An agent can have several places. What the row opens is the one its shown work belongs to.
        const place = team.hubs.find(h => h.members.some(s => s.id === m.id && s.jobs?.some(j => j.id === job?.id)))?.id ?? own[0]!
        const details = () => select?.({ hubs: [place] })
        const on = !!focus && 'hubs' in focus && focus.hubs.some(id => own.includes(id))
        return <tr key={m.id} data-agent={m.id} className={'border-t border-border-subtle h-32 cursor-pointer [&_td]:px-8 [&_td]:truncate ' + (on ? 'bg-hover' : '')}
          onClick={details} {...light?.(here)}>
          <td title={m.name + ' · ' + m.id}>{m.terminal && open
            ? <Button variant="link" size="bare" className="max-w-full font-semibold" title={t('Open terminal')}
              onClick={event => { event.stopPropagation(); open(m.terminal!) }}><span className="truncate">{m.name}</span></Button>
            : <strong>{m.name}</strong>}{m.replacement && <span className="text-secondary"> · {replacementLabel(m.replacement)}</span>}</td>
          <td>{[m.role, m.cli !== 'unknown' && m.cli, m.model].filter(Boolean).join(' · ') || '—'}</td>
          <td><OneOf values={distinct(placed.map(s => folder(s, s.workspace!)))} full={distinct(placed.map(s => [placeLabel(s.workspaceKind, sharing.get(s.workspace!)?.size), s.workspace].filter(Boolean).join(' · ')))} /></td>
          <td><OneOf values={distinct(branches).map(shortRef)} /></td>
          <td><div className="flex items-center gap-6">
            <button type="button" className="min-w-0 line-clamp-1 text-left whitespace-normal [overflow-wrap:anywhere]" title={job?.goal ?? t('Details')}
              onClick={event => { event.stopPropagation(); details() }}>{job?.goal ?? '—'}</button>
            {more > 0 && <span className="shrink-0 rounded-pill bg-elevated px-6 text-11" title={t('Open assignments') + ' · ' + (more + 1)}>+{more}</span>}
          </div></td>
          <td>{stalled ? <StallBeacon member={stalled} open={open} />
            : pulse ? <span className="flex items-center gap-6"><PulseDot pulse={pulse} /><span className="truncate">{pulseWord(pulse)}</span></span> : '—'}</td>
          <td><ContextGauge fact={fullest(group)} /></td>
        </tr>
      })}</tbody>
    </table>
  </div>
}

const DOCK = 'sp-agentops-dock'

/** The team in one line, and under it the table of who works where. */
export function WorkDock(props: TableProps) {
  const [open, toggle] = useWindowPref(DOCK, raw => raw !== 'closed', value => value ? null : 'closed')
  const found = [...teamPulse(props.team, props.view).values()]
  if (!found.length) return null
  const count = (...states: string[]) => found.filter(pulse => states.includes(pulse)).length
  const context = fullest(props.team.hubs.flatMap(h => h.members))
  const facts = props.team.status === 'archived' ? [] : ([
    ['working', tc('team', 'Active'), count('working', 'reviewing')], ['review', t('In review'), count('review')],
    ['waiting', tc('team', 'Waiting'), count('waiting')],
    ...(['quiet', 'assigned', 'blocked'] as const).map(state => [state, pulseWord(state), count(state)] as const).filter(([, , n]) => n),
  ] as const)
  return <section className="mt-16 rounded-card border border-border-default bg-surface overflow-hidden">
    <button type="button" aria-expanded={open} onClick={() => toggle(!open)}
      className="w-full flex flex-wrap items-center gap-x-16 gap-y-4 px-12 py-8 text-12 text-left">
      <span className="inline-flex items-center gap-4 text-13 font-medium">{open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}{t('Who works where')}</span>
      {facts.map(([state, word, n]) => <span key={state} className="inline-flex items-center gap-6"><PulseDot pulse={state} />{word} · {n}</span>)}
      {context && <span className="inline-flex items-center gap-6">{t('Fullest context')} <ContextGauge fact={context} /></span>}
    </button>
    {open && <WorkTable {...props} />}
  </section>
}
