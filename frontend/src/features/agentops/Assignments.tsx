import { useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t, tc } from '../../i18n/scope/aqua'
import { useCommand } from './commands'
import { label } from './Display'
import { ActionModal, CommandError } from './GraphReview'
import { MessageAgent } from './MessageAgent'
import type { Job, Member, ProjectView, Seat, TeamView } from './view'

type Context = { member: Member; team: TeamView; view: ProjectView }

/** Start now, or accept and wait for a go. */
export function StartChoice({ title, value, clearable = false, change }: {
  title: string; value: string; clearable?: boolean; change: (start: string) => void
}) {
  return <PillGroup label={title} value={value} clearable={clearable} onChange={change}
    options={['go', 'wait'].map(key => [key, label(key)])} />
}

/** The server names an action it allows or explains. Any other is not offered, and nothing is loaded for it. */
function offers(view: ProjectView, job: Job, action: 'go' | 'cancel') {
  const { allowed, reason } = view.permission(job.id, action)
  return allowed || !!reason
}

/** An offered action of one assignment, open or closed with its reason. */
function JobAction({ view, job, action, title, busy, start }: {
  view: ProjectView; job: Job; action: 'go' | 'cancel'; title: string; busy?: boolean; start: () => void
}) {
  const { allowed, reason } = view.permission(job.id, action)
  return <div>
    <Button size="sm" disabled={!allowed || busy} onClick={start}>{title}</Button>
    {!allowed && <p>{reason}</p>}
  </div>
}

/** Giving work needs the right to the graph and an active team. */
const mayAssign = ({ team, view }: Pick<Context, 'team' | 'view'>) =>
  view.permission(team.id, 'ops_work').allowed && view.permission(team.id, 'ops_graph').allowed

function Assign({ member, seat, team, view, close }: Context & { seat: Seat; close: () => void }) {
  const command = useCommand(view.project)
  const [goal, describe] = useState('')
  const [start, choose] = useState('go')
  const title = t('Give an assignment')
  return <ActionModal label={title} busy={command.isPending} close={close} heading={<h2>{title} · {member.name} · {team.name}</h2>}>
    <form className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (!goal.trim() || command.isPending) return
      command.mutate({ op: 'ops_work', body: { action: 'create', participation_id: seat.id, goal: goal.trim(), start } }, { onSuccess: close })
    }}>
      <label className={FIELD_LABEL}>{t('What to do')}
        <textarea className={FIELD} rows={3} value={goal} onChange={e => describe(e.target.value)} /></label>
      <StartChoice title={tc('ops', 'Start')} value={start} change={choose} />
      <CommandError command={command} />
      <Button type="submit" variant="primary" className="self-start" disabled={!goal.trim() || command.isPending}>{title}</Button>
    </form>
  </ActionModal>
}

export function AllowStart({ job, view }: Context & { job: Job }) {
  const command = useCommand(view.project)
  const title = t('Allow start')
  return <div className="flex flex-col gap-4">
    <JobAction {...{ view, job, title }} action="go" busy={command.isPending} start={() => {
      command.reset()
      command.mutate({ op: 'ops_work', body: {
        action: 'go', assignment: job.id, expected_version: job.version,
      } })
    }} />
    {command.refusal && <p role="alert">{command.refusal}</p>}
  </div>
}

/** Stops the work and nothing else. */
function CancelJob({ job, member, view, close }: Context & { job: Job; close: () => void }) {
  const command = useCommand(view.project)
  const [reason, explain] = useState('')
  const title = t('Cancel assignment')
  return <ActionModal label={title} busy={command.isPending} close={close} heading={<h2>{title} · {member.name} · {job.goal}</h2>}>
    <form className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (command.isPending) return
      command.mutate({ op: 'ops_work', body: { action: 'cancel', assignment: job.id, expected_version: job.version,
        reason: reason.trim() || undefined } }, { onSuccess: close })
    }}>
      <p>{t('The agent gets a message to stop this work. Its terminal and files stay. The assignment cannot be restored, but you can give a new one.')}</p>
      <label className={FIELD_LABEL}>{t('Reason (optional)')}
        <textarea className={FIELD} rows={2} value={reason} onChange={e => explain(e.target.value)} /></label>
      <CommandError command={command} />
      <Button type="submit" variant="primary" className="self-start" disabled={command.isPending}>{title}</Button>
    </form>
  </ActionModal>
}

/** What a participant was given, how far it got, and the operator's next step for it. */
export function Jobs(context: Context) {
  const { member, view } = context
  const [asked, ask] = useState<Job>()
  const [dropped, drop] = useState<Job>()
  return <>
    {member.jobs?.map(job => {
      const begun = job.status === 'started' || !!job.startedAt
      return <div key={job.id} className="flex flex-col gap-4">
        <span>{[job.goal, context.team.status !== 'archived' && label(job.status), job.goAt && !begun && label('go_at')].filter(Boolean).join(' · ')}</span>
        {context.team.status !== 'archived' && <div className="flex flex-wrap gap-4 empty:hidden">
          {!begun && !job.goAt && offers(view, job, 'go') && <AllowStart {...context} job={job} />}
          {!begun && <Button size="sm" onClick={() => ask(job)}>{t('Ask for status')}</Button>}
          {offers(view, job, 'cancel') &&
            <JobAction {...{ view, job }} action="cancel" title={t('Cancel assignment')} start={() => drop(job)} />}
        </div>}
      </div>
    })}
    {dropped && <CancelJob {...context} job={dropped} close={() => drop(undefined)} />}
    {asked && <MessageAgent to={member} title={t('Ask for status')} close={() => ask(undefined)}
      draft={t('How is the assignment “{goal}” going?', { goal: asked.goal })} />}
  </>
}

/** The assignments on a participant's card, with the way to give one more. */
export function Assignments(context: Context) {
  const [open, show] = useState(false)
  const { seat } = context.member
  return <div className="flex flex-col gap-8 text-12 break-words">
    <Jobs {...context} />
    {seat && mayAssign(context) && <Button size="sm" className="self-start" onClick={() => show(true)}>{t('Give an assignment')}</Button>}
    {open && seat && <Assign {...context} seat={seat} close={() => show(false)} />}
  </div>
}
