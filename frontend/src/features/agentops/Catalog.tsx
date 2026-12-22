import { Registry } from './Registry'
import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/aqua'
import { Access } from './Access'
import { GraphEditor } from './GraphEditor'
import { RoleEditor } from './RoleEditor'
import { RuleDetails } from './Routes'
import { SettingsEditor, type SettingTarget } from './SettingsEditor'
import type { ProjectView, TeamView, ModelChoice } from './view'

function Roles({ view }: { view: ProjectView }) {
  const [role, select] = useState<string>()
  const [subject, pick] = useState<string>()
  const agent = view.agents.find(a => a.sessionRef === subject)
  const access = view.permission('project', 'catalog')
  return <>
    <div><Button disabled={!access.allowed} onClick={() => select('')}>{t('Create role')}</Button>
      {!access.allowed && <p>{access.reason ?? t('Unavailable')}</p>}
    </div>
    {view.roles.map(r => <div className="flex items-center gap-8 flex-wrap" key={r.id}>
      <strong>{r.name}</strong>
      <span>{r.builtin ? t('Built-in') : t('Custom')} · {t('Version')} {r.version}</span>
      <Button onClick={() => select(r.id)}>{t('Edit role')}</Button>
    </div>)}
    <h3>{t('Role and permissions')}</h3>
    {view.agents.map(a => <div key={a.id} className="flex items-center gap-8 flex-wrap">
      <Button onClick={() => pick(a.sessionRef)}>{a.name} · {a.id}</Button>
      {a.role && <span>{a.roleName ?? a.role} · {t('Version')} {a.templateVersion}</span>}
    </div>)}
    {role !== undefined && (!role || view.roles.some(r => r.id === role)) &&
      <RoleEditor view={view} role={view.roles.find(r => r.id === role)} close={() => select(undefined)} />}
    {agent && <Access agent={agent} view={view} close={() => pick(undefined)} />}
  </>
}

function choice(model?: ModelChoice) {
  return [model?.cli, model?.model, model?.tier, model?.reasoning].filter(v => v != null && v !== '').join(' · ') || '—'
}

export function Catalog({ section, view, team }: { section: string; view: ProjectView; team?: TeamView }) {
  const [target, edit] = useState<SettingTarget>()
  const [creating, create] = useState(false)
  const config = view.settings
  const graph = team && view.permission(team.id, 'ops_graph')
  const names = new Map(view.teams.flatMap(group => group.hubs.map(h => [h.id, h.name] as const)))
  return <div className="flex flex-col gap-12 text-13">
    {section === 'roles' && <Roles view={view} />}
    {section === 'types' && <>
      {view.graph.types.map(r => <details key={r.id}>
        <summary className="cursor-pointer">{r.purpose} · {t('Version')} {r.version}</summary>
        <RuleDetails rules={r} names={names} />
      </details>)}
      <div><Button disabled={!graph?.allowed} onClick={() => create(true)}>{t('Create connection type')}</Button>
        {!graph?.allowed && <p>{team ? graph?.reason ?? t('Unavailable') : t('No teams yet')}</p>}
      </div>
      {creating && team && <GraphEditor team={team} view={view} initial={{ typeEditor: true }} close={() => create(false)} />}
    </>}
    {section === 'models' && <>
      <h3>{t('Default model')}</h3>
      <div><Button onClick={() => edit('project')}>{t('Project')} · {view.project}</Button> {choice(config.model_defaults)}</div>
      {team && <div><Button onClick={() => edit('team')}>{t('Team')} · {team.name}</Button> {choice(team.defaults)}</div>}
      <div><Button onClick={() => edit('tier')}>{t('Tiers')}</Button></div>
      {Object.entries(config.tiers ?? {}).map(([name, item]) => <p key={name}>{name} · {choice(item)}</p>)}
    </>}
    {section === 'registry' && <Registry view={view} settings={() => edit('registry')} />}
    {section === 'settings' && <>
      <div><Button onClick={() => edit('registry')}>Registry</Button> {config.registry ? t('On') : t('Off')}</div>
      <p>{t('Creation roots')} · {config.create_roots?.join(', ') || '—'}</p>
      <p>{t('Scan roots')} · {config.scan_roots?.join(', ') || t('No scan performed')}</p>
      <p>{t('Base revision')} · {config.base || '—'}</p>
    </>}
    {target && <SettingsEditor view={view} team={team} target={target} close={() => edit(undefined)} />}
  </div>
}
