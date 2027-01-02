import type { ReactNode } from 'react'
import { SquareTerminal, TriangleAlert } from 'lucide-react'
import { Card } from '../../components/primitives/Card'
import { IconButton } from '../../components/primitives/IconButton'
import { t } from '../../i18n/scope/aqua'
import { STALL_WORD, stallFor } from '../terminal/stall'
import { ContextGauge } from './ContextGauge'
import { contextOf, fullest } from './contextFacts'
import { replacementLabel } from './Display'
import { seenHelpers } from './helperRecords'
import { currentJob, hubPulse, memberPulse, PULSE_COLOR, pulseWord, stallOf, type Pulse, type Reviewed } from './memberState'
import type { Light } from './flow'
import type { HubView, Member, ProjectView, TeamView } from './view'

export type Open = (session: string) => void

/** A check run by the server has no participant to miss. */
const emptyWord = ({ purpose }: HubView) => purpose === 'check' ? t('Automatic check') : purpose === 'off' ? t('Turned off') : t('Vacant')

export function PulseDot({ pulse }: { pulse: Pulse }) {
  return <span aria-hidden="true" className="w-8 h-8 shrink-0 rounded-pill" style={{ background: PULSE_COLOR[pulse] }} />
}

/** The amber beacon of a terminal that waits for somebody. It leads straight there. */
export function StallBeacon({ member, open }: { member: Member; open?: Open }) {
  const stall = stallOf(member)
  if (!stall) return null
  const text = [STALL_WORD[stall.value], stallFor(stall.since ?? '')].filter(Boolean).join(' · ')
  const look = 'inline-flex items-center gap-4 min-w-0 max-w-full rounded-pill px-8 py-2 text-11 font-medium'
  const style = { color: 'var(--status-amber-ink)', background: 'color-mix(in srgb, var(--status-amber) 22%, var(--bg-surface))' }
  const body = <><TriangleAlert size={11} aria-hidden="true" className="shrink-0" /><span className="truncate">{text}</span></>
  return member.terminal && open
    ? <button type="button" className={look} style={style} title={t('Open terminal') + ' · ' + text}
      onClick={event => { event.stopPropagation(); open(member.terminal!) }}>{body}</button>
    : <span className={look} style={style}>{body}</span>
}

/** One dot for each internal helper seen on open work, up to five, and their number. */
function Satellites({ members }: { members: Member[] }) {
  const count = members.reduce((n, m) => n + (m.helpers ? seenHelpers(m.helpers) : 0), 0)
  if (!count) return null
  const title = t('Internal helpers') + ' · ' + count
  return <span role="img" aria-label={title} title={title} className="inline-flex gap-2 shrink-0">
    {Array.from({ length: Math.min(count, 5) }, (_, i) => <span key={i} className="w-4 h-4 rounded-pill bg-status-info" />)}
  </span>
}

const Line = ({ children, className = '' }: { children: ReactNode; className?: string }) =>
  <div className={'flex items-center gap-6 min-w-0 h-16 ' + className}>{children}</div>

/** What a place tells at a glance, each fact on a line of its own. The rest is in the inspector. */
export function TeamNode({ hub, team, view, reviewed, open, chosen, dim, select, light, link, accept }: {
  hub: HubView; team: TeamView; view: ProjectView; reviewed: Reviewed; open: Open
  chosen: boolean; dim: boolean; select: () => void; light: ReturnType<Light>
  /** Dragging this card onto another one connects them. */
  link: boolean; accept: (from: string) => void
}) {
  const over = team.status === 'archived'
  const { members } = hub
  const only = members.length === 1 ? members[0]! : undefined
  // Nothing goes on in an archived team, whatever its agents said last.
  const pulse = over ? 'idle' : hubPulse(hub, view, reviewed)
  const { job, more } = currentJob(members)
  const queue = view.graph.requests.filter(r => r.to === hub.id && r.status === 'queued').length
  const failed = hub.failures.length
  const meta = only ? [only.name !== hub.name && only.name !== only.id && only.name, only.role, only.cli !== 'unknown' && only.cli, only.model].filter(Boolean).join(' · ')
    : members.length ? t('{n} participants', { n: members.length }) + ' · ' + t('taking requests: {n}', { n: members.filter(m => m.availability === 'available').length }) : ''
  const stalled = over ? undefined : members.find(stallOf)
  const replaced = members.find(m => m.replacement)
  return <Card data-direction={hub.id} data-pulse={pulse} tabIndex={-1} padding="none"
    className={'relative w-[232px] px-12 py-10 flex flex-col gap-4 text-12 cursor-pointer transition-opacity duration-med focus:outline-none focus:ring-2 '
      + (chosen ? 'ring-2 ' : '') + (dim ? 'opacity-40' : '')}
    style={{ borderColor: PULSE_COLOR[pulse], borderStyle: pulse === 'quiet' ? 'dashed' : undefined }}
    onClick={select} {...light}
    draggable={link} onDragStart={event => {
      event.dataTransfer.setData('application/x-agentops-hub', hub.id)
      event.dataTransfer.effectAllowed = 'link'
    }} onDragOver={event => {
      if (link && event.dataTransfer.types.includes('application/x-agentops-hub')) event.preventDefault()
    }} onDrop={event => {
      const from = event.dataTransfer.getData('application/x-agentops-hub')
      if (!link || !from || from === hub.id) return
      event.preventDefault()
      accept(from)
    }}>
    <Line>
      <PulseDot pulse={pulse} />
      <button type="button" aria-expanded={chosen} title={hub.name} className="min-w-0 truncate text-13 font-semibold text-left"
        onClick={event => { event.stopPropagation(); select() }}>{hub.name}</button>
      <span className="flex-1" />
      <Satellites members={members} />
      {only?.terminal && <IconButton size={16} label={t('Open terminal') + ' · ' + only.name}
        onClick={event => { event.stopPropagation(); open(only.terminal!) }}><SquareTerminal size={13} /></IconButton>}
    </Line>
    <Line className="text-11 text-secondary"><span className="truncate" title={meta}>{replaced ? replacementLabel(replaced.replacement) : meta || hub.blocked || (!failed && emptyWord(hub))}</span></Line>
    <Line>
      {job ? <><span className="line-clamp-1 [overflow-wrap:anywhere]" title={job.goal}>{job.goal}</span>
        {more > 0 && <span className="shrink-0 rounded-pill bg-elevated px-6 text-11 tabular" title={t('Open assignments') + ' · ' + (more + 1)}>+{more}</span>}</>
        : <span className="text-tertiary">{members.length ? t('No assignment') : hub.argv ? <code className="line-clamp-1 text-11" title={hub.argv.join(' ')}>{hub.argv.join(' ')}</code> : '—'}</span>}
    </Line>
    <Line className="text-11">
      {failed ? <span className="text-status-red truncate">{t('Launch failed')}</span>
        : !over && !!members.length && (stalled ? <StallBeacon member={stalled} open={open} /> : <span className="truncate">{pulseWord(pulse)}</span>)}
      {queue > 0 && <span className="shrink-0 text-secondary">{t('Queue')} · {queue}</span>}
      <span className="flex-1" />
      <ContextGauge fact={only ? contextOf(only) : fullest(members)} />
    </Line>
    {members.length > 1 && <ul className="m-0 p-0 pt-4 list-none border-t border-border-subtle">{members.map(member => <li key={member.seat?.id ?? member.id}>
      <Line className="text-11">
        <PulseDot pulse={over ? 'idle' : memberPulse(member, hub.id, reviewed)} />
        <span className="truncate" title={member.name}>{member.name}</span><span className="flex-1" />
        {member.terminal && <IconButton size={16} label={t('Open terminal') + ' · ' + member.name}
          onClick={event => { event.stopPropagation(); open(member.terminal!) }}><SquareTerminal size={12} /></IconButton>}
      </Line></li>)}</ul>}
  </Card>
}
