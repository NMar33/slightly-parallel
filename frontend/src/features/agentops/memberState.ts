import { t, tc } from '../../i18n/scope/aqua'
import { isProgram } from './flow'
import type { HubView, Job, Member, ProjectView, TeamView } from './view'

/** What one look at a card has to tell, the most pressing first. */
export const STATES = ['blocked', 'review', 'waiting', 'quiet', 'reviewing', 'working', 'assigned', 'idle'] as const
export type Pulse = typeof STATES[number]

export const pulseWord = (pulse: Pulse) => ({
  blocked: t('Needs attention'), review: t('In review'), waiting: tc('team', 'Waiting'),
  quiet: t('No new events'), reviewing: t('Reviewing'), working: t('Working'), assigned: t('Not started'), idle: t('No active work'),
})[pulse]

export const PULSE_COLOR: Record<Pulse, string> = {
  blocked: 'var(--status-amber)', review: 'var(--status-info)', waiting: 'var(--status-purple)',
  quiet: 'var(--status-neutral)', reviewing: 'var(--brand)', working: 'var(--brand)', assigned: 'var(--text-tertiary)', idle: 'var(--border-strong)',
}

/** The terminal shows something that holds the agent up. */
export function stallOf(member: Member) {
  const fact = member.overview?.terminal
  return fact?.value && fact.value !== 'no_known_stall' ? { ...fact, value: fact.value } : undefined
}

/** Whether the work of this participant is being reviewed right now. Others in its place go on with theirs. */
export type Reviewed = (member: Member, hub: string) => boolean
export function underReview(view: ProjectView): Reviewed {
  const open = view.graph.requests.filter(r => r.status === 'queued' || r.status === 'assigned')
  return (member, hub) => open.some(r => r.from === hub && (r.assignment
    ? !!member.jobs?.some(job => job.id === r.assignment) : r.author === member.id))
}

export function memberPulse(member: Member, hub: string, reviewed: Reviewed): Pulse {
  const { overview, state, jobs } = member
  if (stallOf(member) || overview?.error?.value) return 'blocked'
  if (reviewed(member, hub)) return 'review'
  if (member.waits?.length || state?.status === 'waiting') return 'waiting'
  if (typeof overview?.quiet_s?.value === 'number') return 'quiet'
  if (overview?.reviews?.length) return 'reviewing'
  if (state?.status === 'started' || jobs?.some(job => job.status === 'started')) return 'working'
  return jobs?.length ? 'assigned' : 'idle'
}

/** A queue that nobody here takes. A full reviewer frees up by itself, this waits for the operator. */
export const stuckQueue = (view: ProjectView, hub: HubView) =>
  !isProgram(hub) && view.graph.requests.some(r => r.to === hub.id && r.status === 'queued' && r.code === 'no_available_participant')
  && !hub.members.some(m => m.availability === 'available')

export function hubPulse(hub: HubView, view: ProjectView, reviewed: Reviewed): Pulse {
  if (hub.failures.length || stuckQueue(view, hub)) return 'blocked'
  const pulses = hub.members.map(m => memberPulse(m, hub.id, reviewed))
  return STATES.find(state => pulses.includes(state)) ?? 'idle'
}

/** The newest open assignment, and how many more there are. One participant's stand in the order they were given. */
export function currentJob(members: Member[]): { job?: Job; more: number } {
  const time = (job: Job) => Date.parse(job.startedAt ?? job.goAt ?? '') || 0
  const job = members.flatMap(m => m.jobs?.at(-1) ?? []).reduce<Job | undefined>((best, next) =>
    best && time(best) > time(next) ? best : next, undefined)
  return { job, more: Math.max(0, members.reduce((n, m) => n + (m.jobs?.length ?? 0), 0) - 1) }
}

/** Each agent once, with every place it has in this team. */
export function teamPulse(team: TeamView, view: ProjectView) {
  const reviewed = underReview(view)
  const found = new Map<string, Pulse>()
  for (const hub of team.hubs) for (const member of hub.members) {
    const pulse = memberPulse(member, hub.id, reviewed), known = found.get(member.id)
    if (!known || STATES.indexOf(pulse) < STATES.indexOf(known)) found.set(member.id, pulse)
  }
  return found
}
