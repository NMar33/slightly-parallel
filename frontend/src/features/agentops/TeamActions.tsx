import { Lifecycle } from './Lifecycle'
import { useFormValidation } from '../../hooks/useFormValidation'
import { useState, type FormEvent } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useCommand } from './commands'
import { AgentOptions } from './Display'
import { LaunchForm, type LaunchDraft } from './LaunchForm'
import { LaunchResults } from './LaunchResults'
import type { ProjectView, TeamView } from './view'

const actions = {
  create_team: t('Create team'),
  add_current: t('Add current agent'),
  spawn: t('Launch'),
}
type Action = keyof typeof actions

export function TeamActions({ view, team, pick, adding, left, keep }: {
  view: ProjectView; team?: TeamView; pick: (id: string) => void
  /** Grows each time another place asks for the form that adds a working agent. */
  adding?: number
  /** A launch closed before it was sent. The page holds it, so a visit to Settings does not lose it. */
  left?: LaunchDraft; keep?: (draft?: LaunchDraft) => void
}) {
  const validation = useFormValidation()
  const command = useCommand(view.project)
  const [action, choose] = useState<Action>()
  const [version, record] = useState<number>()
  const [asked, answer] = useState(adding)
  const permission = (key: Action) => {
    const local = team && key === 'spawn' && view.permission(team.id, key)
    return local && (local.allowed || local.reason) ? local : view.permission('project', key)
  }
  if (adding !== asked) {
    answer(adding)
    choose('add_current')
    record(team?.version)
  }
  // An archived team takes nobody and starts nothing. Its one line says so.
  const shown = (Object.keys(actions) as Action[]).filter(key => key === 'create_team' || team?.status !== 'archived')
  const available = action && permission(action).allowed && (action !== 'spawn' || !!team)
  const creating = action === 'create_team' || !team
  const changed = !creating && version !== team.version

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!validation.validate(event.currentTarget)) return
    if (!action || !available || command.isPending || changed) return
    const fields = new FormData(event.currentTarget)
    const value = (key: string) => String(fields.get(key) ?? '').trim()
    const changes: Record<string, string>[] = []
    if (action === 'add_current') {
      const agentId = value('agent')
      const purpose = value('purpose') || 'coordinate'
      const chosen = view.agents.find(a => a.id === agentId)
      const hubName = chosen?.name || chosen?.roleName || (purpose === 'coordinate' ? t('Coordination') : t('Work'))
      changes.push({ op: 'hub', key: 'place', name: hubName, purpose })
      changes.push({ op: 'join', hub_id: 'place', agent_id: agentId })
    }
    const body = creating ? { name: value('team'), changes } : { team_id: team.id, expected_version: version, changes }
    command.mutate({ op: 'ops_graph', body }, {
      onSuccess: result => {
        if (result.team_id) pick(result.team_id)
        choose(undefined)
      },
    })
  }

  return (
    <div className="flex flex-col gap-8 text-13">
      <div className="flex flex-wrap gap-8">
        {shown.map(key => {
          const access = permission(key)
          return <div key={key}>
            <Button disabled={!access.allowed || (key === 'spawn' && !team) || command.isPending} onClick={() => {
              validation.clear()
              command.reset()
              choose(key)
              record(team?.version)
            }}>{actions[key]}</Button>
            {!access.allowed && <p className="text-12 text-secondary">{access.reason || t('Unavailable')}</p>}
          </div>
        })}
      </div>
      {team && <Lifecycle view={view} team={team} />}
      {team && <LaunchResults view={view} team={team} />}
      {available && action === 'spawn' && team &&
        <LaunchForm view={view} team={team} kept={left?.team === team.id ? left : undefined}
          close={draft => { keep?.(draft); choose(undefined) }} />}
      {available && action !== 'spawn' && <form noValidate onChange={validation.clear} key={action} className="flex items-end flex-wrap gap-8" onSubmit={submit}>
        {creating && <label className={FIELD_LABEL}>{t('Team name')} <input className={FIELD} {...validation.field('team')} required pattern=".*\S.*" /></label>}
        {action === 'add_current' && <>
          <label className={FIELD_LABEL}>{t('Agent')} <select className={FIELD} {...validation.field('agent')} required autoFocus defaultValue="">
            <option value="">{t('Select agent')}</option>
            <AgentOptions agents={view.agents.filter(a => a.terminal)} />
          </select></label>
          <label className={FIELD_LABEL}>{t('Direction')} <select className={FIELD} {...validation.field('purpose')}>
            <option value="coordinate">{t('Coordination')}</option>
            <option value="work">{t('Work')}</option>
          </select></label>
        </>}
        {validation.error}
        {changed && <span role="alert">{t('Team changed. Select the action again.')}</span>}
        <Button type="submit" variant="primary" disabled={changed || command.isPending}>
          {t('Confirm')}
        </Button>
        <Button disabled={command.isPending} onClick={() => { choose(undefined); command.reset() }}>{t('Close')}</Button>
      </form>}
      {command.refusal && <p role="alert">{command.refusal}</p>}
    </div>
  )
}
