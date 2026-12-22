import { Catalog } from './Catalog'
import { PillGroup } from '../../components/PillGroup'
import { useEffect, useState } from 'react'
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Confirm } from '../../components/Confirm'
import { PageHeader } from '../../components/PageHeader'
import { Switch } from '../../components/Switch'
import { FIELD } from '../../components/ui'
import { EmptyState } from '../../components/states/EmptyState'
import { PageGuide } from '../visions/parts'
import { api, qk } from '../../lib/api'
import { SETTINGS_QUERY_KEY, saveSettings } from '../../lib/settings'
import { showTerminal } from '../../lib/terminal'
import { t } from '../../i18n/scope/aqua'
import { MODE, projectQuery, useProjectView } from './snapshot'
import { Search, type Found } from './Search'
import { TeamGraph } from './TeamGraph'
import { TeamActions } from './TeamActions'

export default function AgentOpsPage() {
  const client = useQueryClient()
  const projects = useQuery({ queryKey: qk.snapshot(), queryFn: ({ signal }) => api.snapshot(signal) })
  const [selected, select] = useState('')
  const [teamId, pick] = useState('')
  const codes = projects.data?.projects.map(p => p.code) ?? []
  const project = codes.includes(selected) ? selected : codes[0] ?? ''
  const [section, navigate] = useState('teams')
  const [overview, watch] = useState(false)
  const [target, aim] = useState<Found>()
  const standalone = section === 'settings' || section === 'registry'
  const { mode, view, error } = useProjectView(project, standalone, overview)
  const active = mode === true || standalone ? section : ''
  const [review, setReview] = useState(false)
  const cancelReview = () => setReview(false)
  if (review && mode !== true) cancelReview()
  const previews = useQueries({ queries: review ? codes.map(code => ({
    ...projectQuery(code), enabled: mode === true,
  })) : [] })
  const pending = new Map(previews.flatMap(q => q.data?.pending.map(row => [row.id, row.label] as const) ?? []))
  const change = useMutation({
    mutationFn: (enabled: boolean) => saveSettings({ [MODE]: enabled }),
    onSuccess: async () => {
      cancelReview()
      await client.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY })
      await client.invalidateQueries({ queryKey: ['agentops'] })
    },
  })
  const team = view?.teams.find(team => team.id === teamId) ?? view?.teams[0]
  const shown = team?.id
  useEffect(() => {
    if (!target?.hub || shown !== target.team.id) return
    const card = [...document.querySelectorAll<HTMLElement>('[data-direction]')].find(el => el.dataset.direction === target.hub!.id)
    card?.focus()
    card?.scrollIntoView?.({ block: 'center', inline: 'center' })
  }, [target, shown])
  return (
    <div className="flex flex-col gap-16 p-24">
      <PageHeader variant="tool" title="AgentOps" actions={
        <Switch on={mode === true} disabled={mode === undefined || change.isPending}
          label={t('Team mode')} onChange={enabled => enabled ? change.mutate(true) : setReview(true)} />
      }>
        {(mode === true || standalone) && <select aria-label={t('Project')} className={FIELD} value={project}
          onChange={e => { select(e.target.value); pick('') }}>
          {codes.map(code => <option key={code}>{code}</option>)}
        </select>}
      </PageHeader>
      {review && mode === true && <>
        <strong>{t('Active launches and requests across projects')}</strong>
        {previews.some(q => q.isError) && <p role="alert">{t('Some projects could not be checked.')}</p>}
        <ul>{Array.from(pending, ([id, line]) => <li key={id}>{line}</li>)}</ul>
        <Confirm cancelLabel={t('Cancel')} text={t('New assignments will stop. Terminals stay open and queues are saved.')}
          action={t('Turn off team mode')} busy={change.isPending || projects.isPending || previews.some(q => q.isLoading)}
          onYes={() => change.mutate(false)} onNo={cancelReview} />
      </>}
      <PageGuide id="agentops" examples={0} guide={{
        intro: [t('Team mode adds a team view to Terminal. Manual groups keep their order.')],
        parts: [[t('Role'), t('One role applies to the agent across projects. Permissions are granted separately.')]],
        steps: [t('Choose a project and add a coordinator.'), t('Open the team graph to see who is working and who is waiting.')],
      }} />
      {(change.error || projects.error || error) && <p role="alert">{(change.error ?? projects.error ?? error)?.message}</p>}
      <PillGroup label="AgentOps" wrap value={active} clearable={false} onChange={navigate}
        options={mode === true ? [
          ['teams', t('Teams')], ['roles', t('Roles')], ['types', t('Connection types')],
          ['models', t('Models and tiers')], ['registry', 'Registry'], ['settings', t('Settings')],
        ] : [['registry', 'Registry'], ['settings', t('Settings')]]} />
      {view && (standalone || (mode === true && view.enabled)) && <>
        {(active === 'teams' || (team && ['models', 'types'].includes(active))) && (
          team ? <select className={FIELD} aria-label={t('Team')} value={team.id} onChange={e => pick(e.target.value)}>
            {view.teams.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select> : <EmptyState title={t('No teams yet')} subtitle={t('Start with an existing agent or create a team.')} />)}
        {active !== 'teams'
          ? <Catalog key={JSON.stringify([project, team?.id, active])} section={active} view={view} team={team} />
          : <>
              <Search key={project} view={view} open={row => { pick(row.team.id); aim(row) }} />
              <TeamActions key={JSON.stringify(['actions', project, team?.id])} view={view} team={team} pick={pick} />
              {team && <TeamGraph key={JSON.stringify(['graph', project, team.id])} view={view} team={team} open={showTerminal} watch={watch} />}
          </>}
      </>}
    </div>
  )
}
