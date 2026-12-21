import { useFormValidation } from '../../hooks/useFormValidation'
import { useState, type FormEvent } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useCommand } from './commands'
import type { ProjectView, TeamView } from './view'

const actions = {
  create_team: t('Create team'),
  add_current: t('Add current agent'),
  spawn: t('Launch'),
}
type Action = keyof typeof actions

export function TeamActions({ view, team, pick }: {
  view: ProjectView; team?: TeamView; pick: (id: string) => void
}) {
  const validation = useFormValidation()
  const command = useCommand(view.project)
  const [action, choose] = useState<Action>()
  const [version, record] = useState<number>()
  const [addPlace, setAddPlace] = useState(false)
  const permission = (key: Action) => {
    const local = team && key === 'spawn' && view.permission(team.id, key)
    return local && (local.allowed || local.reason) ? local : view.permission('project', key)
  }
  const available = action && permission(action).allowed && (action !== 'spawn' || !!team)
  const creating = action === 'create_team' || !team
  const changed = !creating && version !== team.version

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!validation.validate(event.currentTarget)) return
    if (!action || !available || command.isPending || changed) return
    const fields = new FormData(event.currentTarget)
    const value = (key: string) => String(fields.get(key) ?? '').trim()
    if (action === 'spawn' && team && !addPlace) {
      const item = {
        key: 'new', name: value('name'), role_id: value('role'), hub_id: value('hub'), cli: value('cli'),
        start: value('start'), mode: 'new', workspace: { type: 'project' },
      }
      command.mutate({ op: 'ops_spawn', body: { team_id: team.id, items: [item] } })
      return
    }
    const changes: Record<string, string>[] = []
    if (action === 'add_current' || addPlace) {
      changes.push({ op: 'hub', key: 'place', name: value('place'), purpose: addPlace ? 'work' : value('purpose') })
      if (!addPlace) changes.push({ op: 'join', hub_id: 'place', agent_id: value('agent') })
    }
    const body = creating ? { name: value('team'), changes } : { team_id: team.id, expected_version: version, changes }
    command.mutate({ op: 'ops_graph', body }, {
      onSuccess: result => {
        if (result.team_id) pick(result.team_id)
        if (addPlace) record(result.version)
        else choose(undefined)
        setAddPlace(false)
      },
    })
  }

  return (
    <div className="flex flex-col gap-8 text-13">
      <div className="flex flex-wrap gap-8">
        {(Object.keys(actions) as Action[]).map(key => {
          const access = permission(key)
          return <div key={key}>
            <Button disabled={!access.allowed || (key === 'spawn' && !team) || command.isPending} onClick={() => {
              validation.clear()
              command.reset()
              choose(key)
              record(team?.version)
              setAddPlace(false)
            }}>{actions[key]}</Button>
            {!access.allowed && <p className="text-12 text-secondary">{access.reason || t('Unavailable')}</p>}
          </div>
        })}
      </div>
      {available && <form noValidate onChange={validation.clear} key={action} className="flex items-end flex-wrap gap-8" onSubmit={submit}>
        {creating && <label>{t('Team name')} <input className={FIELD} {...validation.field('team')} required pattern=".*\S.*" /></label>}
        {action === 'add_current' && <>
          <label>{t('Agent')} <select className={FIELD} {...validation.field('agent')} required defaultValue="">
            <option value="">{t('Select agent')}</option>
            {view.agents.filter(a => a.terminal).map(a => <option key={a.id} value={a.id}>{a.name} · {a.id}</option>)}
          </select></label>
          <label>{t('Direction')} <select className={FIELD} {...validation.field('purpose')}>
            <option value="coordinate">{t('Coordination')}</option>
            <option value="work">{t('Work')}</option>
          </select></label>
        </>}
        {(action === 'add_current' || addPlace) &&
          <label>{t('Hub name')} <input className={FIELD} {...validation.field('place')} required pattern=".*\S.*" /></label>}
        {action === 'spawn' && team && !addPlace && <>
          <label>{t('Hub')} <select className={FIELD} {...validation.field('hub')} required defaultValue="">
            <option value="">{t('Choose a hub')}</option>
            {team.hubs.map(h => <option key={h.id} value={h.id}>{h.name}</option>)}
          </select></label>
          <Button disabled={command.isPending} onClick={() => { command.reset(); setAddPlace(true) }}>{t('New hub')}</Button>
          <label>{t('Name')} <input className={FIELD} {...validation.field('name')} required pattern=".*\S.*" /></label>
          <label>{t('Role')} <select {...validation.field('role')} className={FIELD} required defaultValue="">
            <option value="">{t('Select a role')}</option>
            {view.roles.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
          </select></label>
          <label>CLI <input className={FIELD} {...validation.field('cli')} required /></label>
          <label>{t('Start')} <select {...validation.field('start')} className={FIELD} defaultValue="" required>
            <option value="">{t('Choose')}</option>
            <option value="wait">{t('Wait')}</option>
            <option value="go">{t('Start now')}</option>
          </select></label>
          <span>{t('New session in the project directory')}</span>
        </>}
        {validation.error}
        {changed && <span role="alert">{t('Team changed. Select the action again.')}</span>}
        <Button type="submit" variant="primary" disabled={changed || command.isPending || !!command.data?.items}>
          {addPlace ? t('Create hub') : t('Confirm')}
        </Button>
        <Button disabled={command.isPending} onClick={() => { choose(undefined); command.reset() }}>{t('Close')}</Button>
      </form>}
      {command.refusal && <p role="alert">{command.refusal}</p>}
      {command.data?.items?.map(item => <p role="status" key={item.name}>{item.name} · {item.stage} {item.reason || item.error || item.failure}</p>)}
    </div>
  )
}
