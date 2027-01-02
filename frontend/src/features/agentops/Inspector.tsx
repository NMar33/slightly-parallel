import { useEffect, useRef, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { IconButton } from '../../components/primitives/IconButton'
import { t } from '../../i18n/scope/aqua'
import { topDialog } from '../project/useModalA11y'
import { Access } from './Access'
import { Queue } from './Activity'
import { Assignments } from './Assignments'
import { Availability } from './Availability'
import { useCommand, wayOn } from './commands'
import { CompactContext, ContextGauge } from './ContextGauge'
import { contextOf } from './contextFacts'
import { label, replacementLabel, withId } from './Display'
import { isProgram, type Focus, type Pair } from './flow'
import type { Selection } from './GraphEditor'
import { RetryItem } from './LaunchResults'
import { permission } from './lifecyclePreview'
import { MemberFacts, Write } from './MemberFacts'
import { memberPulse, pulseWord, type Reviewed } from './memberState'
import { Observations } from './Observations'
import { PairRoutes } from './Routes'
import { ballText } from './RouteLines'
import { PulseDot, StallBeacon, type Open } from './TeamNode'
import type { HubView, Member, ProjectView, TeamView } from './view'

/** What a built-in role already says about its place. */
const ROLE_PURPOSE: Record<string, string> = { coordinator: 'coordinate', worker: 'work', critic: 'review' }
const purposeName = (purpose: string) => purpose === 'coordinate' ? t('Coordination') : purpose === 'work' ? t('Work')
  : purpose === 'review' ? label('review') : purpose === 'check' ? t('Automatic check') : purpose === 'off' ? t('Turned off') : purpose

interface Context {
  team: TeamView; view: ProjectView; open: Open; pairs: Pair[]; reviewed: Reviewed
  edit?: (selection: Selection) => void
  replace: (seat: string) => void
  select: (focus: Focus) => void
}

function MemberPanel({ member, hub, team, view, open, reviewed, replace }: Context & { member: Member; hub: HubView }) {
  const [access, showAccess] = useState(false)
  const over = team.status === 'archived'
  const agent = view.agents.find(a => a.id === member.id)
  const context = contextOf(member)
  const purpose = ROLE_PURPOSE[agent?.role ?? ''] !== hub.purpose && purposeName(hub.purpose)
  const meta = [member.role, purpose, member.cli !== 'unknown' && member.cli, member.model].filter(Boolean).join(' · ')
  const sharing = new Set(team.hubs.flatMap(h => h.members)
    .filter(m => m.workspaceKind === 'project' && m.workspace === member.workspace).map(m => m.id)).size
  const replaceable = permission(view, team, 'replace').allowed && view.permission(hub.id, 'replace').allowed
  const pulse = memberPulse(member, hub.id, reviewed)
  return <section className="flex flex-col gap-8 pt-12 border-t border-border-subtle">
    <div className="flex flex-wrap items-center gap-8">
      <h4 className="m-0 text-13 break-words">{member.name}</h4>
      {member.name !== member.id && <code className="text-11 text-tertiary">{member.id}</code>}
      {!over && <span className="inline-flex items-center gap-4 text-12"><PulseDot pulse={pulse} />{pulseWord(pulse)}</span>}
      {!over && <StallBeacon member={member} open={open} />}
    </div>
    {member.replacement && <span>{replacementLabel(member.replacement)}</span>}
    {meta && <span className="text-secondary">{meta}</span>}
    {context && <ContextGauge fact={context} wide />}
    <div className="flex flex-wrap gap-8">
      {member.terminal && <Button size="sm" onClick={() => open(member.terminal!)}>{t('Open terminal')}</Button>}
      <Write member={member} />
      {member.seat && replaceable && <Button size="sm" onClick={() => replace(member.seat!.id)}>{t('Replace participant')}</Button>}
      {context && member.seat && !over && view.permission(team.id, 'ops_graph').allowed &&
        <CompactContext {...{ view, team, hub, member }} seat={member.seat.id} fact={context} />}
      {agent && <Button size="sm" onClick={() => showAccess(true)}>{t('Role and permissions')}</Button>}
    </div>
    <h5 className="m-0 text-12 text-secondary">{t('Assignments')}</h5>
    {!member.jobs?.length && <span className="text-tertiary">{t('No assignment')}</span>}
    <Assignments {...{ member, team, view }} />
    <MemberFacts member={member} view={view} sharing={sharing} over={over} />
    {hub.members.length > 1 && <Availability {...{ member, team, view }} />}
    {member.helpers && <Observations helpers={member.helpers} />}
    {member.reason && <span className="text-secondary">{member.reason}</span>}
    {access && agent && <Access view={view} agent={agent} close={() => showAccess(false)} />}
  </section>
}

/** Ends one participation. Unfinished work makes the server refuse, and only then can it be forced. It stands on the
 *  place, so what it has to say outlives the participant. */
function StopParticipant({ hub, team, view }: { hub: HubView; team: TeamView; view: ProjectView }) {
  const command = useCommand(view.project)
  const [question, ask] = useState<string>()
  const title = t('Stop the agent')
  const allowed = permission(view, team, 'replace').allowed && view.permission(hub.id, 'replace').allowed
  const seated = allowed ? hub.members.flatMap(member => member.seat ? [{ member, seat: member.seat.id }] : []) : []
  // The question is about one agent and goes when that agent leaves the place.
  const asked = seated.find(({ seat }) => seat === question)
  const way = wayOn(command.error)
  const stop = (seat: string, force: boolean) => {
    // Forcing is a new request: the refused one did nothing.
    command.reset()
    command.mutate({ op: 'team_control', body: { op: 'stop', team_id: team.id, slot: hub.name, participation_id: seat, ...(force && { force }) } },
      { onSuccess: () => ask(undefined), onError: error => { if (wayOn(error) === 'gone') ask(undefined) } })
  }
  return <div className="flex flex-col items-start gap-8 empty:hidden">
    {!asked && seated.map(({ member, seat }) => <Button key={seat} size="sm" disabled={command.isPending}
      onClick={() => { command.reset(); ask(seat) }}>{title}{hub.members.length > 1 && ' · ' + member.name}</Button>)}
    {asked && <Confirm cancelLabel={t('Cancel')} action={way === 'force' ? t('Stop anyway') : title} busy={command.isPending}
      text={withId(asked.member) + '. ' + t('The agent leaves this place and its tab closes. Its open assignments and review requests are cancelled. The chat and files stay. Unsaved work in the terminal is lost.')}
      onYes={() => stop(asked.seat, way === 'force')} onNo={() => { command.reset(); ask(undefined) }} />}
    {(asked || way === 'gone') && command.refusal && <p role="alert" className="m-0">{command.refusal}</p>}
    {command.data?.terminal && <p role="alert" className="m-0">{t('The agent left the place, but its terminal is still open.')}</p>}
  </div>
}

function HubPanel({ hub, ...context }: Context & { hub: HubView }) {
  const { team, view, edit, pairs, select } = context
  const manager = team.hubs.find(h => h.id === hub.manager)
  const name = (id: string) => team.hubs.find(h => h.id === id)?.name ?? t('Unknown')
  const own = pairs.filter(p => p.a === hub.id || p.b === hub.id)
  return <>
    <p className="m-0 text-secondary">{[purposeName(hub.purpose), manager && t('Manager') + ' · ' + manager.name].filter(Boolean).join(' · ')}</p>
    {edit && <div className="flex flex-wrap gap-8">
      <Button size="sm" onClick={() => edit({ from: hub.id })}>{t('Edit')}</Button>
      <Button size="sm" onClick={() => edit({ from: hub.id, to: '' })}>{t('Connect')}</Button>
      {hub.members.length > 0 && view.permission(team.id, 'ops_graph').allowed &&
        <Button size="sm" onClick={() => edit({ from: hub.id, action: 'join' })}>{t('Add participant')}</Button>}
    </div>}
    <Queue {...{ view, team, hub }} />
    {hub.blocked && <p className="m-0">{hub.blocked}</p>}
    {!hub.members.length && !isProgram(hub) && !hub.blocked && !hub.failures.length && <p className="m-0">{t('Vacant')}</p>}
    {hub.argv && <code className="text-11 break-words">{hub.argv.join(' ')}</code>}
    {hub.failures.map(failure => <div key={failure.id} className="flex flex-col items-start gap-4 break-words">
      <strong>{failure.name !== hub.name && failure.name + ' · '}{t('Launch failed')}</strong>
      {failure.reason}
      {team.launches.flatMap(l => l.items).filter(item => item.id === failure.id).map(item =>
        <RetryItem key={item.id} {...{ view, team, item }} />)}
    </div>)}
    {hub.members.map(member => <MemberPanel key={member.seat?.id ?? member.id} {...context} {...{ member, hub }} />)}
    <StopParticipant {...{ hub, team, view }} />
    {!!own.length && <section className="flex flex-col items-start gap-4 pt-12 border-t border-border-subtle">
      <h5 className="m-0 text-12 text-secondary">{t('Connections')}</h5>
      {own.map(pair => <Button key={pair.key} variant="link" size="bare" className="text-left" onClick={() => select({ pair: pair.key })}>
        {[name(pair.a === hub.id ? pair.b : pair.a), ...pair.types, pair.ball && ballText(pair.ball, name)].filter(Boolean).join(' · ')}</Button>)}
    </section>}
  </>
}

/** The right-hand panel of one place or one pair. It lies over the page, so the graph keeps its shape. */
export function Inspector({ chosen, close, docked, ...context }: Context & { chosen: Focus; close: () => void; docked?: boolean }) {
  const panel = useRef<HTMLElement>(null)
  const { team, pairs } = context
  const key = 'pair' in chosen ? chosen.pair : chosen.hubs[0]
  const latest = useRef(close)
  useEffect(() => { latest.current = close })
  useEffect(() => {
    const before = document.activeElement
    panel.current?.focus({ preventScroll: true })
    return () => { if (before instanceof HTMLElement && before.isConnected) before.focus({ preventScroll: true }) }
  }, [key])
  useEffect(() => {
    // In the capture phase, so a dialog over the panel is still on the stack and takes its Escape alone.
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape' && !topDialog()) latest.current() }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [])
  const hub = 'hubs' in chosen ? team.hubs.find(h => h.id === key) : undefined
  const pair = 'pair' in chosen ? pairs.find(p => p.key === key) : undefined
  if (!hub && !pair) return null
  const name = (id: string) => team.hubs.find(h => h.id === id)?.name ?? t('Unknown')
  const title = hub?.name ?? `${name(pair!.a)} ${pair!.forward && pair!.back ? '↔' : pair!.forward ? '→' : '←'} ${name(pair!.b)}`
  const body: ReactNode = hub ? <HubPanel key={hub.id} {...context} hub={hub} /> : <>
    {pair!.ball && <p className="m-0 font-medium">{ballText(pair!.ball, name)}</p>}
    <PairRoutes routes={pair!.routes} view={context.view} team={team} edit={context.edit} />
  </>
  return <aside ref={panel} tabIndex={-1} data-team-inspector data-routes aria-label={t('Details') + ' · ' + title}
    className={(docked ? 'absolute' : 'fixed') + ' inset-y-0 right-0 z-dropdown w-[420px] max-w-[94vw] overflow-y-auto bg-surface border-l border-border-strong shadow-lg p-16 flex flex-col gap-12 text-12 text-primary outline-none'}>
    <div className="flex items-start justify-between gap-8">
      <h3 className="m-0 text-16 break-words min-w-0">{title}</h3>
      <IconButton label={t('Close')} onClick={close}><X size={14} /></IconButton>
    </div>
    {body}
  </aside>
}
