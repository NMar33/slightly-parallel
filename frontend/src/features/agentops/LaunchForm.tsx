import { useRef, useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { useFormValidation } from '../../hooks/useFormValidation'
import { t } from '../../i18n/scope/aqua'
import { GrantActions, grantScope } from './Access'
import { useCommand } from './commands'
import { expiresAt } from './Expiry'
import { GraphEditor } from './GraphEditor'
import { ActionModal } from './GraphReview'
import { AdvancedLaunchFields, ContextFields, creationBlock, defaultRoleId, isLaunchableHub, LaunchFields, PrimaryLaunchFields, registered, workspace, type Options } from './LaunchFields'
import { ItemResult, LaunchTerms, WorkspaceUsers } from './LaunchResults'
import { fitReasoning, validChoice } from './ModelFields'
import { linesOf } from './RoleFields'
import type { ProjectView, TeamView } from './view'

interface Draft extends Options {
  key: string
  name: string
  work?: string
  goal?: string
  /** One to a line. They follow the role's own instructions. */
  instructions?: string
  rights?: Rights
}

/** Permissions for the new participant, in this team of this project only. */
interface Rights { actions: string[] }

/** A workspace as the server takes it; omit blank optional strings so server defaults apply. */
function sent(place?: Options['workspace']) {
  if (!place) return
  const { lifetime, ...raw } = place
  const fields: Record<string, unknown> = { type: raw.type }
  for (const [k, v] of Object.entries(raw)) {
    if (k === 'type' || v === undefined) continue
    if (typeof v === 'string' && !v.trim()) continue
    fields[k] = typeof v === 'string' ? v.trim() : v
  }
  return lifetime === undefined ? fields
    : { ...fields, temporary: !!lifetime, expires_at: lifetime && expiresAt(lifetime) }
}

function packet(view: ProjectView, team: TeamView, defaults: Options, drafts: Draft[], defaultHub: string) {
  const { model, ...fields } = defaults
  function grant({ actions }: Rights) {
    return { actions, scope: grantScope(view, team.id) }
  }
  function place(row: Draft) {
    const chosen = row.workspace && workspace(row.workspace, defaults.workspace)
    const resource = chosen?.resource_id && registered(view).find(r => r.id === chosen.resource_id)
    return resource ? { ...chosen, resource_version: resource.version } : sent(chosen)
  }
  return {
    team_id: team.id,
    defaults: { ...fields, ...model, hub_id: defaultHub, start: fields.start ?? 'go', mode: 'new', workspace: sent(fields.workspace) },
    items: drafts.map(({ model, goal, instructions, rights, ...row }) => ({
      ...row,
      hub_id: row.hub_id ?? defaultHub,
      name: row.name.trim(),
      mode: row.mode ?? 'new',
      start: row.start ?? defaults.start ?? 'go',
      ...(row.mode !== 'fork' && model),
      ...(goal?.trim() && { goal: goal.trim() }),
      ...(rights && { grants: [grant(rights)] }),
      ...(instructions?.trim() && { overrides: { added_duties: linesOf(instructions) } }),
      workspace: place({ model, ...row }) ?? sent(fields.workspace),
    })),
  }
}

/** Which of the many fields a message means: the agent's name and the label over the field. */
function fieldName(field: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement) {
  const agent = field.closest('[data-launch]')?.querySelector('legend')?.textContent
  return [agent, field.labels?.[0]?.firstChild?.textContent?.trim()].filter(Boolean).join(' · ')
}

/** A launch that was filled in and closed before it was sent. */
export interface LaunchDraft { team: string; defaults: Options; drafts: Draft[] }

export function LaunchForm({ view, team, kept, close }: {
  view: ProjectView; team: TeamView; kept?: LaunchDraft
  /** Told what was filled in, unless it was launched. */
  close: (left?: LaunchDraft) => void
}) {
  const validation = useFormValidation()
  const launchableHubs = team.hubs.filter(isLaunchableHub)
  const initialHub = launchableHubs.find(h => h.purpose === 'work')?.id ?? launchableHubs[0]?.id
  const initialRole = defaultRoleId(view)
  const [defaults, setDefaults] = useState<Options>(kept?.defaults ?? { start: 'go', model: {}, workspace: { type: 'project' } })
  const [drafts, setDrafts] = useState<Draft[]>(kept?.drafts ?? [{ key: 'new', name: '', role_id: initialRole, hub_id: initialHub, model: {} }])
  const command = useCommand(view.project)
  const [hub, create] = useState(false)
  const sequence = useRef(1 + Math.max(0, ...drafts.map(d => Number(d.key.split('-')[1]) || 0)))
  const leave = () => close(command.data ? undefined : { team: team.id, defaults, drafts })
  const defaultHub = defaults.hub_id ?? ''
  const valid = validChoice(defaults.model) && drafts.every(d => (!d.rights || d.rights.actions.length > 0) && (d.mode === 'fork' || validChoice(d.model)) &&
    !creationBlock(workspace(d.workspace, defaults.workspace), view.settings))
  const shared = drafts.length > 1
  const title = t('Launch')
  const heading = <h2>{title} · {view.project} · {team.name}</h2>
  const confirmed = command.data?.items?.map(item =>
    team.launches.flatMap(l => l.items).find(row => row.id === item.id && Number(row.version) >= Number(item.version)) ?? item)
  if (hub) return <GraphEditor view={view} team={team} initial={{}} close={() => create(false)} />
  return <ActionModal label={title} busy={command.isPending} close={leave} heading={heading}>
    {confirmed ? <div role="status">
      {confirmed.map(item => <div key={item.key}><ItemResult item={item} /><LaunchTerms view={view} item={item} /><WorkspaceUsers view={view} item={item} /></div>)}
    </div> : <form noValidate className="flex flex-col gap-12" onChange={validation.clear}
      onSubmit={event => {
        event.preventDefault()
        if (!valid || command.isPending || !validation.validate(event.currentTarget, fieldName)) return
        const body = packet(view, team, defaults, drafts, defaultHub)
        command.mutate({ op: 'ops_spawn', body }, {
          onSuccess: result => {
            if (!result.items?.some(item => item.error || item.stage === 'failed')) close(undefined)
          },
        })
      }}>
      <fieldset className="flex flex-col gap-12 min-w-0" disabled={command.isPending}>
        {shared && <fieldset className="flex flex-col gap-10 min-w-0">
          <legend className="text-13 font-semibold pb-8">{t('Launch defaults')}</legend>
          <LaunchFields view={view} team={team} value={defaults} change={next => {
            validation.clear()
            setDefaults(next)
            // An agent without a CLI of its own follows this one, and its level must fit it.
            if (next.model.cli !== defaults.model.cli)
              setDrafts(all => all.map(row => row.model.cli ? row : { ...row, model: fitReasoning(row.model, next.model.cli) }))
          }} shared />
        </fieldset>}
        {drafts.map((draft, index) => {
          function update(patch: Partial<Draft>) {
            validation.clear()
            setDrafts(all => all.map(row => row.key === draft.key ? { ...row, ...patch } : row))
          }
          return <fieldset key={draft.key} data-launch={draft.key} className="flex flex-col gap-10 min-w-0 border-t border-border-default">
            <legend className="text-13 font-semibold py-8 pr-8 break-words">{draft.name.trim() || `${t('Agent')} ${index + 1}`}</legend>
            <div className="grid grid-cols-2 gap-12">
              <label className={FIELD_LABEL}>{t('Name')} <input className={FIELD} required maxLength={80} pattern=".*\S.*"
                {...validation.field(draft.key)} value={draft.name} onChange={e => update({ name: e.target.value })} /></label>
              <PrimaryLaunchFields view={view} value={draft} change={update} defaults={defaults} />
            </div>
            <label className={FIELD_LABEL}>{t('First assignment')}
              <textarea className={FIELD} rows={2} value={draft.goal ?? ''} disabled={!!draft.work} onChange={e => update({ goal: e.target.value })} /></label>
            <details className="text-12">
              <summary className="cursor-pointer text-secondary">{t('More options')}</summary>
              <div className="flex flex-col gap-10 mt-8">
                {view.permission(team.id, 'ops_graph').allowed && <Button size="sm" className="self-start" onClick={() => create(true)}>{t('New hub')}</Button>}
                {view.graph.works.length > 0 && <label className={FIELD_LABEL}>{t('Work')}
                  <select className={FIELD} value={draft.work ?? ''} disabled={!!draft.goal?.trim()} onChange={e => update({ work: e.target.value || undefined })}>
                    <option value="">—</option>
                    {view.graph.works.map(w => <option key={w.id} value={w.id}>{w.goal} · {w.id}</option>)}
                  </select>
                </label>}
                <ContextFields view={view} value={draft} change={update} />
                <AdvancedLaunchFields view={view} team={team} value={draft} change={update} defaults={defaults} />
                <label className={FIELD_LABEL}>{t('Personal instructions')}
                  <textarea className={FIELD} rows={2} value={draft.instructions ?? ''} onChange={e => update({ instructions: e.target.value })} /></label>
                <p className="text-12 text-secondary">{t('They are added to the instructions of the role.')}</p>
                <Switch label={t('Permissions for the new participant')} on={!!draft.rights}
                  onChange={on => update({ rights: on ? { actions: [] } : undefined })} />
                {draft.rights && <>
                  <GrantActions actions={draft.rights.actions} setActions={actions => update({ rights: { actions } })} />
                  {!draft.rights.actions.length && <p>{t('Choose at least one permission.')}</p>}
                </>}
              </div>
            </details>
            {shared && <Button className="self-start" onClick={() =>
              setDrafts(all => all.filter(row => row.key !== draft.key))}>{t('Remove')}</Button>}
          </fieldset>
        })}
        <Button className="self-start" onClick={() => setDrafts([...drafts, {
          key: 'new-' + sequence.current++, name: '',
          role_id: defaults.role_id ? undefined : initialRole,
          hub_id: defaults.hub_id ? undefined : initialHub,
          model: {},
        }])}>{t('Add agent')}</Button>
      </fieldset>
      {validation.error}
      {command.refusal && <p role="alert">{command.refusal}</p>}
      <div className="flex gap-8">
        <Button type="submit" variant="primary" disabled={!valid || command.isPending}>{title}</Button>
      </div>
    </form>}
  </ActionModal>
}
