import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/aqua'
import { useReview } from './commands'
import { label } from './Display'
import { ReviewModal } from './GraphReview'
import type { Member, ProjectView, Seat, TeamView } from './view'

type Context = { member: Member; team: TeamView; view: ProjectView }

/** The server hands the queue out only to participants marked available. */
export function Intake({ member, seat, team, view, named }: Context & { seat: Seat; named?: boolean }) {
  const state = useReview(view.project, close)
  function close() {
    state.back()
    state.save.reset()
  }
  const stop = member.availability === 'available'
  const title = label(stop ? 'availability_off' : 'availability_on')
  return <>
    <Button size="sm" className="self-start"
      onClick={() => state.review({ op: 'ops_graph', body: { team_id: team.id, expected_version: team.version, changes: [{
        op: 'availability', participation_id: seat.id, expected_version: seat.version,
        availability: stop ? 'busy' : 'available',
      }] } })}>{title}{named && ' · ' + member.name}</Button>
    {state.edit && <ReviewModal {...{ view, team, state, close }} label={title}
      heading={<h2>{title} · {member.name} · {team.name}</h2>}>{null}</ReviewModal>}
  </>
}

/** Whether a participant takes requests, how many it has, and the switch for it. */
export function Availability({ member, team, view }: Context) {
  return <div className="flex flex-col gap-4 text-12">
    <p>{member.availability && member.availability !== 'unknown' ? label(member.availability) : t('Whether it takes requests is unknown')} · {t('Busy slots')} · {member.busy ?? t('Unknown')} / {member.capacity ?? '—'}</p>
    {member.seat && view.permission(team.id, 'ops_graph').allowed && <Intake {...{ member, team, view }} seat={member.seat} />}
  </div>
}
