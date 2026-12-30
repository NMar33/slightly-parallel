import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/aqua'
import { useCommand } from './commands'
import { label } from './Display'
import type { Member, ProjectView, Seat, TeamView } from './view'

type Context = { member: Member; team: TeamView; view: ProjectView }

/** The server hands the queue out only to participants marked available. */
export function Intake({ member, seat, team, view, named }: Context & { seat: Seat; named?: boolean }) {
  const command = useCommand(view.project)
  const stop = member.availability === 'available'
  const title = label(stop ? 'availability_off' : 'availability_on')
  return <div className="flex flex-col gap-4">
    <Button size="sm" className="self-start" disabled={command.isPending}
      onClick={() => {
        command.reset()
        command.mutate({ op: 'ops_graph', body: { team_id: team.id, expected_version: team.version, changes: [{
          op: 'availability', participation_id: seat.id, expected_version: seat.version,
          availability: stop ? 'busy' : 'available',
        }] } })
      }}>{title}{named && ' · ' + member.name}</Button>
    {command.refusal && <p role="alert">{command.refusal}</p>}
  </div>
}

/** Whether a participant takes requests, how many it has, and the switch for it. */
export function Availability({ member, team, view }: Context) {
  const canEdit = member.seat && view.permission(team.id, 'ops_graph').allowed
  const hasCounts = member.busy != null || member.capacity != null
  if (!canEdit && !hasCounts && (!member.availability || member.availability === 'unknown')) return null
  return <div className="flex flex-col gap-4 text-12">
    {(hasCounts || (member.availability && member.availability !== 'unknown')) && <p className="text-secondary">
      {[member.availability && member.availability !== 'unknown' ? label(member.availability) : null,
        hasCounts ? `${t('Busy slots')} · ${member.busy ?? 0} / ${member.capacity ?? '—'}` : null].filter(Boolean).join(' · ')}
    </p>}
    {canEdit && member.seat && <Intake {...{ member, team, view }} seat={member.seat} />}
  </div>
}
