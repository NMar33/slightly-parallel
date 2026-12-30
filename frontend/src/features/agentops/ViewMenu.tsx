import { useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { t } from '../../i18n/scope/aqua'
import { useTerminalFacts } from './snapshot'
import { Item } from '../aqua/app/parts'
import { useMembership } from './MirrorScreen'
import type { WindowTab } from './windowViews'

export default function ViewMenu({ tab, open, back, close, finish, count }: {
  tab: WindowTab; open?: (project: string) => void; back?: () => void; close: () => void
  finish: () => void; count?: number
}) {
  const [step, set] = useState<'projects' | 'finish'>()
  // Only close in 1 click when the server explicitly confirmed the chat is not an active team member.
  const confirmedNonMember = tab.active_member === false
  const member = useMembership(tab.agent_id, step === 'projects')
  const impact = useTerminalFacts(tab.project, tab.id, tab.agent_id, 'finish_terminal_id', step === 'finish' && !confirmedNonMember)
  if (step === 'projects' && open) {
    const data = member.data
    const projects = data?.agent_id === tab.agent_id
      ? [...new Set([data.home, ...data.members])].filter(p => p && data.members.includes(p)) : []
    return <>
      <Item onClick={() => set(undefined)}>{t('Back')}</Item>
      {member.isFetching ? <p role="status">{t('Loading')}</p> :
        member.isError || !projects.length ? <p role="alert">{t('Project membership could not be verified.')}</p> :
        projects.map(project => <Item key={project} onClick={() => open(project)}>
          {project === data?.home ? t('Home project: {project}', { project }) : project}
        </Item>)}
    </>
  }
  if (step === 'finish') {
    const affected = impact.data?.affected_teams
    const teams = affected && [...new Map(affected.map(team => [team.team_id, team])).values()]
    return <>
      {impact.isFetching ? <p role="status">{t('Checking changes')}</p> :
        impact.isError || !teams ? <p role="alert">{t('Affected teams could not be verified.')}</p> :
          <>
            <p className="text-12">{t('Open views')} · {count ?? t('Unknown')}</p>
            <p className="text-12">{t('Affected teams')} · {teams.length}</p>
            {teams.map(team => <p key={team.team_id} className="text-12">{team.name} · {affected && affected.filter(t => t.team_id === team.team_id).map(t => t.project).join(', ')}</p>)}
            <Confirm text={t('End this session in every view?')} action={t('End session')}
              cancelLabel={t('Cancel')} onYes={finish} onNo={() => set(undefined)} />
          </>}
      {(impact.isFetching || impact.isError || !teams) && <Item onClick={() => set(undefined)}>{t('Back')}</Item>}
    </>
  }
  return <>
    {open && <Item onClick={() => set('projects')}>{t('Open in project')}</Item>}
    {back && <Item onClick={back}>{t('Back')}</Item>}
    {tab.mirror && <Item onClick={close}>{t('Close this view')}</Item>}
    <Item onClick={() => confirmedNonMember ? finish() : set('finish')}>{t('End session')}</Item>
  </>
}
