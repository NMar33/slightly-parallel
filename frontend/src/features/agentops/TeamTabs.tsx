import { Network } from 'lucide-react'
import { Segmented } from '../../components/Segmented'
import { t } from '../../i18n/scope/aqua'
import { counts } from './projection'
import type { TeamView } from './view'

export function ViewSwitch({ grouped, change }: { grouped: boolean; change: (mode: 'team' | 'group') => void }) {
  return <Segmented label={t('Tab grouping')} shape="pill" className="shrink-0 self-center"
    options={[['group', t('Group')], ['team', t('Team')]]} value={grouped ? 'team' : 'group'} onChange={change} />
}

export function GraphTab({ team, selected, open }: { team: TeamView; selected: boolean; open: () => void }) {
  const { agents, vacant, failed } = counts(team)
  return (
    <button type="button" data-nodrag role="tab" aria-selected={selected} onClick={open}
      className="aq-tab !h-[var(--aq-tab-height,26px)] shrink-0" aria-label={t('Team graph: {name}', { name: team.name })}>
      <Network size={12} />
      <span className="shrink-0 truncate max-w-[110px]">{team.name}</span>
      <span className="shrink-0 text-10 tabular-nums">{agents}</span>
      {!!vacant && <span className="text-10">{t('{n} vacant', { n: vacant })}</span>}
      {!!failed && <span className="text-10 text-status-red">{t('{n} failed', { n: failed })}</span>}
    </button>
  )
}
