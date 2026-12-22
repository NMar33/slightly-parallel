import { label } from './Display'
import { agentLabel } from '../../utils/agentLabel'
import { useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useCommand, type LaunchItem } from './commands'
import { ModelResult } from './ModelFields'
import { counts } from './projection'
import type { ProjectView, TeamView, Values } from './view'

type Context = { view: ProjectView; team: TeamView }

function RetryItem({ item, view, team }: Context & { item: LaunchItem }) {
  const command = useCommand(view.project)
  const [draft, setDraft] = useState<{ version?: number; path: string }>()
  if (!item.id) return null
  const permission = view.permission(item.id, 'retry')
  if (!permission.allowed && !permission.reason) return null
  const workspace = item.parameters?.workspace as Values | undefined
  const path = String(workspace?.path ?? '')
  const editable = ['worktree', 'directory'].includes(String(workspace?.type)) &&
    ['workspace', 'worktree', 'directory'].includes(item.failed_step ?? '')
  const changed = draft && draft.version !== item.version
  function submit() {
    if (!permission.allowed || changed || !draft || command.isPending) return
    const spec = { ...item.parameters }
    delete spec.cli_source
    delete spec.model_source
    if (spec.tier) delete spec.model
    if (editable) spec.workspace = { ...workspace, path: draft.path.trim() }
    command.mutate({ op: 'ops_spawn', body: {
      team_id: team.id, retry: item.id, expected_version: draft.version, items: [spec],
    } }, { onSuccess: () => setDraft(undefined) })
  }
  return <>
    {!draft ? <Button disabled={!permission.allowed} onClick={() => {
      command.reset()
      setDraft({ version: item.version, path })
    }}>{t('Retry')} · {item.name}</Button> : <>
      {editable && <label className={FIELD_LABEL}>{t('Relative path')}
        <input className={FIELD} value={draft.path} disabled={command.isPending || command.isError}
          onChange={e => setDraft({ ...draft, path: e.target.value })} />
      </label>}
      {changed && <p role="alert">{t('Launch changed. Reopen to retry.')}</p>}
      <Confirm cancelLabel={t('Cancel')} text={t('Retry only this item') + ' · ' + item.name}
        action={t('Retry')} busy={!permission.allowed || changed || command.isPending || (editable && !draft.path.trim())}
        onYes={submit} onNo={() => { if (!command.isPending) setDraft(undefined) }} />
      {command.refusal && <p role="alert">{command.refusal}</p>}
    </>}
    {permission.reason && <p>{permission.reason}</p>}
  </>
}

export function ItemResult({ item }: { item: LaunchItem }) {
  const reason = item.reason && item.reason === item.parameters?.context_reason ? undefined : item.reason === 'Waiting for a turn in this batch' ? t('Waiting for a turn in this batch') : item.reason
  return <div className="text-13 break-words">
    <strong>{item.name ?? String(item.parameters?.name ?? item.key)}</strong>
    <ModelResult parameters={item.parameters} />
    {item.error === 'version_conflict' && <p role="alert">
      {t('Settings changed after preview. Review again.')} {(item.fields ?? (Array.isArray(item.parameters?.fields) ? item.parameters.fields : [])).join(', ')}
    </p>}
    <p>{[...[item.stage, item.failed_step, item.error || item.failure].filter(Boolean).map(label), item.reconciliation, reason].filter(Boolean).join(' · ')}</p>
    {item.start && <p>{t('Start')} · {item.start === 'go' ? t('Start now') : t('Wait')}
      {item.delivery_status && ' · ' + t('Brief') + ' · ' + label(item.delivery_status)}
      {item.delivery_error && ' · ' + label(item.delivery_error)}
      {' · ' + t('Assignment') + ' · ' + (item.assignment ?? t('Unknown'))}</p>}
  </div>
}

/** What the launch was asked to start from and what came of it. A running CLI proves no memory transfer. */
export function LaunchContext({ view, item }: { view: ProjectView; item: LaunchItem }) {
  const { mode, source_agent_id: source, context_reason: detail } = item.parameters ?? {}
  if (mode !== 'fork' && mode !== 'inherit') return null
  const name = view.agents.find(a => a.id === source)?.name
  return <p className="text-13 break-words">{[t('Context'), label(mode), name !== source && name, source,
    // The server's words for a refusal already say that nothing was passed on.
    item.inherit && !(item.inherit === 'denied' && detail) ? label('inherit_' + item.inherit) : detail,
  ].filter(Boolean).join(' · ')}</p>
}

/** Who answers for a ready workspace and how many others use it. */
export function WorkspaceUsers({ view, item }: { view: ProjectView; item: LaunchItem }) {
  if (item.remaining_users === undefined) return null
  const id = (item.parameters?.workspace as Values | undefined)?.resource_id
  const address = view.registry?.resources.find(r => r.id === id)?.address
  return <p className="text-13 break-words">{[address, t('Responsible agent') + ' · ' + (item.owner_id
    ? agentLabel({ agent_id: item.owner_id, agent_name: view.registry?.names.get(item.owner_id) }) : t('Unknown')),
  t('Users') + ' · ' + item.remaining_users].filter(Boolean).join(' · ')}</p>
}

export function LaunchResults({ view, team }: Context) {
  const total = counts(team)
  if (!team.launches.length) return null
  return <details className="text-13">
    <summary className="cursor-pointer">{team.name} · {t('Agents')} {total.agents} · {t('Vacant')} {total.vacant} · {t('Launch failed')} {total.failed}</summary>
    {team.launches.map(launch => <div key={launch.id} className="flex flex-col gap-8 my-8">
      <code>{launch.id}</code>
      {launch.items.map(item => <div key={item.id}>
        <ItemResult item={item} />
        <LaunchContext view={view} item={item} />
        <RetryItem {...{ view, team, item }} />
      </div>)}
    </div>)}
  </details>
}
