import { known, label, PermissionNames, Stamp } from './Display'
import { agentLabel } from '../../utils/agentLabel'
import { useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t, tc } from '../../i18n/scope/aqua'
import { showTerminal } from '../../lib/terminal'
import { useCommand, type LaunchItem } from './commands'
import { agentName } from './graphData'
import { FreeChoice, ModelResult } from './ModelFields'
import { namedText, nextStep, reasonText } from './reasons'
import { plain } from './RoleFields'
import { counts } from './projection'
import type { ProjectView, TeamView, Values } from './view'

type Context = { view: ProjectView; team: TeamView }

/** What the project's templates say about the branch and the folder of a launch. */
export function TemplateNames({ names = {} }: Pick<LaunchItem, 'names'>) {
  return ([['branch', t('Branch')], ['path', t('Relative path')]] as const).map(([key, field]) => {
    const row = names[key]
    return row && <p key={key} className="break-words">{[field, ...row.name ? [t('Name by the template'), row.name]
      : [namedText(row, 'notice')]].join(' · ')}</p>
  })
}

/** What can be done about a failed launch: check its terminal, open it, or start it again. */
export function RetryItem({ item, view, team }: Context & { item: LaunchItem }) {
  const command = useCommand(view.project)
  const [draft, setDraft] = useState<{ version?: number; path: string; cli: string }>()
  if (!item.id) return null
  // The server checks the first terminal of an unsettled launch before anything starts again.
  const checking = view.permission(item.id, 'reconcile').allowed
  const action = checking ? 'reconcile' : 'retry'
  const permission = view.permission(item.id, action)
  const terminal = view.permission(item.id, 'open_terminal').allowed && item.session_id
  // An unclear check leaves the launch as it was, so its reason comes only with the answer.
  const unclear = checking && command.data?.items?.find(row => row.id === item.id && row.version === item.version)
  const title = label('launch_' + action)
  if (!permission.allowed && !permission.reason) return null
  const workspace = item.parameters?.workspace as Values | undefined
  const path = String(workspace?.path ?? '')
  const editable = !checking && ['worktree', 'directory'].includes(String(workspace?.type)) &&
    ['workspace', 'worktree', 'directory'].includes(item.failed_step ?? '')
  // Later than the first check the server takes the launch only as it was.
  const otherCli = item.failed_step === 'preflight' && (item.failure === 'cli_unavailable' || item.reason_code === 'cli_unavailable')
  const cli = String(item.parameters?.cli ?? '')
  const changed = draft && draft.version !== item.version
  function submit() {
    if (!permission.allowed || changed || !draft || command.isPending) return
    const spec = { ...item.parameters }
    delete spec.cli_source
    delete spec.model_source
    delete spec.context_reason
    if (spec.tier) delete spec.model
    if (otherCli && draft.cli.trim() !== cli) {
      spec.cli = draft.cli.trim()
      // They were chosen for the other CLI, which would refuse them.
      delete spec.model
      delete spec.reasoning
    }
    if (editable) spec.workspace = { ...workspace, path: draft.path.trim() }
    command.mutate({ op: 'ops_spawn', body: {
      team_id: team.id, retry: item.id, expected_version: draft.version, items: [spec],
    } }, { onSuccess: () => setDraft(undefined) })
  }
  return <>
    {!draft ? <Button disabled={!permission.allowed} onClick={() => {
      command.reset()
      setDraft({ version: item.version, path, cli })
    }}>{title} · {item.name}</Button> : <>
      {otherCli && <FreeChoice label="CLI" options={view.clis} value={draft.cli} change={next => setDraft({ ...draft, cli: next })} />}
      {editable && <label className={FIELD_LABEL}>{t('Relative path')}
        <input className={FIELD} value={draft.path} disabled={command.isPending || command.isError}
          onChange={e => setDraft({ ...draft, path: e.target.value })} />
      </label>}
      {changed && <p role="alert">{t('Launch changed. Reopen to retry.')}</p>}
      <Confirm cancelLabel={t('Cancel')} text={(checking ? t('Check the terminal of this launch') : t('Retry only this item')) + ' · ' + item.name}
        action={title} busy={!permission.allowed || changed || command.isPending || (editable && !draft.path.trim()) || (otherCli && !draft.cli.trim())}
        onYes={submit} onNo={() => { if (!command.isPending) setDraft(undefined) }} />
      {command.refusal && <p role="alert">{command.refusal}</p>}
    </>}
    {terminal && <Button onClick={() => showTerminal(terminal)}>{t('Open terminal')}</Button>}
    {unclear && <p role="status">{[unclear.reason !== item.reason && reasonText(unclear),
      t('If you no longer need this launch, close its terminal and check again. Then you can start it anew.')].filter(Boolean).join(' · ')}</p>}
    {permission.reason && <p>{permission.reason}</p>}
  </>
}

export function ItemResult({ item }: { item: LaunchItem }) {
  const reason = item.reason && item.reason === item.parameters?.context_reason ? undefined : reasonText(item)
  return <div className="text-13 break-words">
    <strong>{item.name ?? String(item.parameters?.name ?? item.key)}</strong>
    <ModelResult parameters={item.parameters} />
    {item.error === 'version_conflict' && <p role="alert">
      {t('Settings changed after preview. Review again.')} {(item.fields ?? (Array.isArray(item.parameters?.fields) ? item.parameters.fields : [])).map(field => known(field) ?? field).join(', ')}
    </p>}
    <p>{[...new Set([...[item.stage, item.failed_step, item.error || item.failure].filter(Boolean).map(label),
      namedText(item, 'reconciliation'), reason, nextStep(item)])].filter(Boolean).join(' · ')}</p>
    {item.start && <p>{tc('ops', 'Start')} · {item.start === 'go' ? t('Start now') : t('Wait')}
      {item.delivery_status && ' · ' + t('Brief') + ' · ' + label(item.delivery_status)}
      {item.delivery_error && ' · ' + label(item.delivery_error)}
      {item.assignment_id && ' · ' + t('Assignment') + ' · ' + label(item.assignment)}</p>}
    {item.stage === 'ready' && item.untaken && item.delivery_status !== 'failed' &&
      <p role="status">{item.assignment === 'delivered' ? t('Identity confirmed. The assignment is delivered, not accepted yet.')
        : t('Identity confirmed. Receipt of the assignment is not.')}</p>}
  </div>
}

/** What the launch was asked to start from and what came of it. A running CLI proves no memory transfer. */
function LaunchContext({ view, item }: { view: ProjectView; item: LaunchItem }) {
  const { mode, source_agent_id: source, context_reason: detail } = item.parameters ?? {}
  if (mode !== 'fork' && mode !== 'inherit') return null
  const name = source && agentName(view, String(source))
  return <p className="text-13 break-words">{[t('Context'), label(mode), name !== source && name, source,
    // The server's words for a refusal already say that nothing was passed on.
    item.inherit && !(item.inherit === 'denied' && detail) ? label('inherit_' + item.inherit) : detail,
  ].filter(Boolean).join(' · ')}</p>
}

/** What else the launch was asked for: its context, a temporary workspace, the first assignment and the permissions. */
export function LaunchTerms({ view, item }: { view: ProjectView; item: LaunchItem }) {
  const { goal, grants } = item.parameters ?? {}
  const place = item.parameters?.workspace as Values | undefined
  const added = (item.parameters?.overrides as Values | undefined)?.added_duties
  return <>
    <LaunchContext view={view} item={item} />
    {place?.temporary === true && <p className="text-13">{t('Temporary trial')} · {t('Expires')} · <Stamp at={String(place.expires_at)} /></p>}
    {typeof goal === 'string' && <p className="text-13 break-words">{t('First assignment')} · {goal}</p>}
    {!!added && <p className="text-13 break-words">{t('Personal instructions')} · {plain(added)}</p>}
    {Array.isArray(grants) && (grants as { actions: string[]; scope?: { team_ids?: string[] }; duration_seconds?: number }[]).map((grant, i) =>
      <p key={i} className="text-13 break-words">{t('Permissions for the new participant')} · <PermissionNames actions={grant.actions} />
        {' · '}{[...(grant.scope?.team_ids ?? []).map(id => view.teams.find(team => team.id === id)?.name ?? id),
          grant.duration_seconds ? t('Hours') + ' · ' + grant.duration_seconds / 3600 : t('Until revoked')].join(' · ')}</p>)}
  </>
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
        <LaunchTerms view={view} item={item} />
        <RetryItem {...{ view, team, item }} />
      </div>)}
    </div>)}
  </details>
}
