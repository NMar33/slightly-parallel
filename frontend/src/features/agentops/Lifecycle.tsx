import { useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ApiError } from '../../lib/getJson'
import { GrantActions, GrantInfo, grantScope } from './Access'
import { AllowStart } from './Assignments'
import { useCommand, useReview } from './commands'
import { AgentOptions, label, PermissionNames, placeLabel, withId } from './Display'
import { Affected, ReviewModal } from './GraphReview'
import { roleName } from './graphData'
import { impact, permission, targets, type Target, type Transition } from './lifecyclePreview'
import { namedText, nextStep, reasonText } from './reasons'
import { WorkspaceState } from './WorkspaceState'
import type { ProjectView, TeamView } from './view'

const titles = { pause: t('Pause team'), resume: t('Resume team'), archive: t('Archive team'), replace: t('Replace participant') }
const archiveHint = t('Routes and team subscriptions will stop permanently. Sessions, tasks and files stay intact.')
type Action = Transition | 'replace'
type Context = { view: ProjectView; team: TeamView }

export function Lifecycle({ view, team }: Context) {
  const command = useCommand(view.project)
  const [replacing, setReplacing] = useState(false)
  const [archiving, setArchiving] = useState(false)
  if (team.status === 'archived') return <strong>{permission(view, team, 'archive').reason ?? label(team.status)}</strong>
  const runTeam = (action: Transition) => {
    command.mutate({ op: 'ops_team', body: { team_id: team.id, expected_version: team.version, action } }, {
      onSuccess: () => { if (action === 'archive') setArchiving(false) },
    })
  }
  return <div className="flex flex-col gap-8">
    <div className="flex flex-wrap items-center gap-8">
      {team.status && <strong>{label(team.status)}</strong>}
      {(Object.keys(titles) as Action[]).map(key => {
        const access = permission(view, team, key)
        if (!access.allowed && (!access.reason || key === (team.status === 'paused' ? 'pause' : 'resume'))) return null
        return <div key={key}>
          <Button disabled={!access.allowed || command.isPending} onClick={() => {
            command.reset()
            if (key === 'replace') { setArchiving(false); setReplacing(true) }
            else if (key === 'archive') setArchiving(true)
            else runTeam(key)
          }}>{titles[key]}</Button>
          {access.reason && <p>{access.reason}</p>}
        </div>
      })}
    </div>
    {archiving && <Confirm text={archiveHint} action={titles.archive} cancelLabel={t('Cancel')} busy={command.isPending}
      onYes={() => runTeam('archive')} onNo={() => setArchiving(false)} />}
    {command.refusal && <p role="alert">{command.refusal}</p>}
    {replacing && <ReplaceParticipant {...{ view, team }} close={() => setReplacing(false)} />}
  </div>
}

/** Closes the terminal of the agent that is being replaced, then looks at the replacement again. */
function StopAgent({ project, seat, again }: { project: string; seat: { participation_id: string; version: number }; again: () => void }) {
  const command = useCommand(project)
  const [asked, ask] = useState(false)
  const title = t('Stop the agent')
  return <>
    {asked ? <Confirm cancelLabel={t('Cancel')} action={title} busy={command.isPending} onNo={() => ask(false)}
      text={t('The tab of the agent closes. The chat and its records stay. Unsaved work in the terminal is lost.')}
      onYes={() => command.mutate({ op: 'ops_stop', body: { participation_id: seat.participation_id, expected_version: seat.version } }, {
        onSuccess: result => { ask(false); if (result.stopped) again() },
      })} /> : <Button className="self-start" onClick={() => { command.reset(); ask(true) }}>{title}</Button>}
    {command.data?.stopped === false && <p role="alert">{reasonText(command.data)}</p>}
    {command.refusal && <p role="alert">{command.refusal}</p>}
  </>
}

function seatName(target: Target) {
  return [target.hub.name, target.member?.name ?? t('Vacant'), target.seat.id].join(' · ')
}

/** `initialSeat` is the place it was opened from. */
export function ReplaceParticipant({ view, team, initialSeat = '', close }: Context & { initialSeat?: string; close: () => void }) {
  const state = useReview(view.project, close)
  const { edit, review, save, back, preview } = state
  const [version] = useState(team.version)
  const [seat, choose] = useState(initialSeat)
  const [to, pick] = useState('')
  const [role, promote] = useState('')
  const [actions, grant] = useState<string[]>([])
  const [requested, move] = useState(true)
  const [brief, write] = useState('')
  const seats = targets(team)
  const target = seats.find(s => s.seat.id === seat)
  const agent = view.agents.find(a => a.id === to)
  const currentRole = agent?.roleName || roleName(view, agent?.role) || agent?.role
  const access = permission(view, team, 'replace', target)
  const transferBlock = target && view.permission(target.seat.id, 'transfer').reason
  const transfer = requested && !transferBlock
  const title = titles.replace
  const valid = !!(target && agent && !target.hub.members.some(m => m.id === to))
  const shown = edit && impact(preview.data, edit, team)
  const changed = team.version !== version || (shown && (shown.cursor !== view.cursor ||
    edit?.body.expected_version !== target?.seat.version ||
    edit?.body.workspace_version !== target?.seat.workspaceVersion || edit?.body.transfer !== transfer ||
    (role && edit?.body.role_version !== agent?.roleVersion)))
  const incompatible = shown?.separate_copy && transfer
  // Without a workspace to hand over, a replacement does not wait for the previous agent.
  const writing = !!shown?.stop_required && !shown.session_stopped
  const blocked = !access.allowed || !valid || changed || incompatible || writing
  const committed = save.data
  const workName = (id: string) => {
    const work = shown?.changes?.find(row => row.type === 'Assignment' && row.id === id)?.after.work_id
    return view.graph.assignments.find(a => a.id === id || a.work === work)?.goal ?? id
  }
  const failure = save.error ?? preview.error
  const body = failure instanceof ApiError ? failure.body as { detail?: unknown } | null : null
  const reason = (body?.detail && typeof body.detail === 'object' ? body.detail : body) as
    { code?: string; separate_copy?: boolean } | null
  const conflict = reason?.code === 'version_conflict'
  const rejected = save.error instanceof ApiError && save.error.status < 500
  const submit = () => {
    if (!access.allowed || !valid || changed || preview.isPending || !target || !agent) return
    review({ op: 'ops_replace', body: {
      participation_id: target.seat.id, expected_version: target.seat.version, to, transfer,
      workspace_version: target.seat.workspaceVersion, brief: brief.trim() || undefined,
      role_id: role || undefined, role_version: role ? agent.roleVersion : undefined,
      grant: actions.length ? { actions, scope: grantScope(view, team.id) } : undefined,
    } })
  }
  const heading = <h2>{title} · {team.name} · {view.project}</h2>
  const warning = <>
    {!access.allowed && <p role="alert">{access.reason ?? t('Unavailable')}</p>}
    {(changed || conflict) && <p role="alert">{t('Team changed. Select the action again.')}</p>}
  </>
  const place = target?.member
  const location = place && [placeLabel(place.workspaceKind), place.workspace, place.branch].filter(Boolean).join(' · ')
  const confirmation = committed ? <div role="status">
    {t('Saved')} · {team.name}
    {committed.awaiting_acceptance && <p>{t('Handover awaiting acceptance')}</p>}
    {team.hubs.flatMap(hub => hub.members).filter(member => member.id === edit?.body.to).flatMap(member =>
      (member.jobs ?? []).filter(job => committed.assignments?.includes(job.id) && view.permission(job.id, 'go').allowed)
        .map(job => <AllowStart key={job.id} {...{ job, member, team, view }} />))}
    {committed.next_step && <p>{nextStep(committed)}</p>}
  </div> : <>
    {warning}
    {preview.isPending && <p role="status">{t('Checking changes')}</p>}
    {failure && <p role="alert">{preview.refusal ?? save.refusal}</p>}
    {reason?.separate_copy && transfer && <p role="alert">{t('Turn off workspace transfer and review again.')}</p>}
    {preview.isSuccess && !shown && <p role="alert">{t('No changes to confirm')}</p>}
    {shown && <>
      {target && agent && <>
        <strong>{seatName(target)} → {withId(agent)}</strong>
        <p>{t('Role')} · {roleName(view, role) ?? currentRole ?? t('No role assigned')}</p>
        {!!agent.grants.length && <details>
          <summary>{t('Existing grants may have expired or apply to another team.')}</summary>
          {agent.grants.map(g => <div className="flex flex-col gap-4 break-words" key={g.id}><GrantInfo grant={g} view={view} /></div>)}
        </details>}
        <p>{t('New permissions')} · <PermissionNames actions={actions} /></p>
        <p>{t('Grants ending')} · {shown.ended?.join(', ') || '—'}</p>
        <p>{t('Dependent grants')} · {shown.dependent_ids?.join(', ') || '—'}</p>
        {shown.workspace ? <>
          <p>{[t('Workspace'), place?.workspaceId === shown.workspace.id && location, shown.workspace.id].filter(Boolean).join(' · ')}</p>
          <p>{t('Writer')} · {shown.workspace.writer || '—'}</p>
          <p>{t('Owned resources')} · {shown.workspace.owned.join(', ') || '—'}</p>
          <p>{t('Shared resources')} · {shown.workspace.shared.join(', ') || '—'}</p>
          <WorkspaceState check={shown.workspace_check} leaving />
        </> : <p>{t('No workspace transfer')}</p>}
        <p>{t('Previous session stopped')} · {shown.session_stopped == null ? t('Unknown')
          : shown.session_stopped ? t('Yes') : t('No')}{shown.stop_reason && ' · ' + namedText(shown, 'stop_reason')}</p>
        {shown.stop_required && !shown.session_stopped && <p role="alert">{t('Writer must stop before transfer')}{writing && ' · ' + t('Stop the agent or turn off workspace transfer, then review again.')}</p>}
        {writing && shown.stop_agent && <StopAgent project={view.project} seat={shown.stop_agent} again={submit} />}
        {shown.stop_required && shown.session_stopped == null && !shown.stop_agent && <p>{t('If you closed the terminal, open the chat again and put the agent to sleep.')}</p>}
        {shown.resource_notice && <p>{namedText(shown, 'resource_notice')}</p>}
        {shown.next_step && <p>{nextStep(shown)}</p>}
        {incompatible && <p role="alert">{t('Turn off workspace transfer and review again.')}</p>}
      </>}
      <p>{t('Open assignments')} · {shown.assignments.map(workName).join(', ') || '—'}</p>
      <p>{t('Affected requests')} · {shown.request_count ?? shown.requests.length}</p>
      {shown.requests.map(id => {
        const request = view.graph.requests.find(r => r.id === id)
        return <div key={id}>{request?.rules?.purpose} {request?.round && 'R' + request.round}
          <code className="text-11 text-tertiary"> {id}</code></div>
      })}
      <Affected changes={shown.changes!} view={view} />
    </>}
    {edit && shown && !blocked && !rejected
      ? <Confirm text={t('Confirm the changes shown above')} cancelLabel={t('Cancel')} action={title}
        busy={save.isPending} onNo={save.isError ? close : back} onYes={() => {
          if (!save.isPending) save.mutate({ ...edit, body: { ...edit.body, expected_cursor: shown.cursor } })
        }} />
      : <Button disabled={preview.isPending || save.isPending} onClick={() => { if (rejected) save.reset(); back() }}>{t('Back')}</Button>}
  </>
  return <ReviewModal {...{ state, heading, confirmation }} label={title}>
    <div className={FIELD_GRID}>
      <label className={FIELD_LABEL}>{t('Current seat')} <select className={FIELD} value={seat} onChange={e => {
        choose(e.target.value); pick(''); promote(''); grant([]); move(true); write('')
      }}>
        <option value="">{t('Choose')}</option>
        {seats.map(s => <option key={s.seat.id} value={s.seat.id}>{seatName(s)}</option>)}
      </select></label>
      <label className={FIELD_LABEL}>{t('New participant')} <select className={FIELD} value={to} onChange={e => {
        pick(e.target.value); promote(''); grant([])
      }}>
        <option value="">{t('Choose')}</option>
        <AgentOptions agents={view.agents.filter(a => !target?.hub.members.some(m => m.id === a.id))} />
      </select></label>
      <label className={FIELD_LABEL}>{t('Role')} <select className={FIELD} value={role} onChange={e => promote(e.target.value)}>
        <option value="">{currentRole ? t('Keep role') + ' · ' + currentRole : agent ? t('No role assigned') : t('Keep role')}</option>
        {view.roles.filter(r => r.id !== agent?.role).map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
      </select></label>
    </div>
    <strong>{t('New permissions')} · {team.name}</strong>
    <GrantActions actions={actions} setActions={grant} />
    {location && <p>{location}</p>}
    <Switch label={t('Transfer workspace and resources')} on={transfer} disabled={!!transferBlock} onChange={move} />
    {transferBlock && <p>{transferBlock}</p>}
    {!transfer && !transferBlock && <p>{t('The previous owner keeps the workspace. Use a separate copy before writing.')}</p>}
    <label className={FIELD_LABEL}>{t('Handover note')} <textarea className={FIELD} value={brief} onChange={e => write(e.target.value)} /></label>
    {warning}
    <Button className="self-start" variant="primary" disabled={!valid || !access.allowed || !!changed || preview.isPending}
      onClick={submit}>{t('Preview')}</Button>
  </ReviewModal>
}
