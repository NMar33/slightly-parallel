import { Place } from './Display'
import { useRef, useState } from 'react'
import { Confirm } from '../../components/Confirm'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { useFormValidation } from '../../hooks/useFormValidation'
import { t, tc } from '../../i18n/scope/aqua'
import { GrantActions, GrantDuration, grantScope, grantSeconds } from './Access'
import { useReview } from './commands'
import { expiresAt } from './Expiry'
import { GraphEditor } from './GraphEditor'
import { ReviewModal } from './GraphReview'
import { ContextFields, creationBlock, LaunchFields, registered, workspace, type Options } from './LaunchFields'
import { ItemResult, LaunchTerms, TemplateNames, WorkspaceUsers } from './LaunchResults'
import { validChoice } from './ModelFields'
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
interface Rights { actions: string[]; hours?: string }

/** A workspace as the server takes it. */
function sent(place?: Options['workspace']) {
  if (!place) return
  const { lifetime, ...fields } = place
  return lifetime === undefined ? fields
    : { ...fields, temporary: !!lifetime, expires_at: lifetime && expiresAt(lifetime) }
}

function packet(view: ProjectView, team: TeamView, defaults: Options, drafts: Draft[]) {
  const { model, ...fields } = defaults
  function grant({ actions, hours }: Rights) {
    return { actions, scope: grantScope(view, team.id), duration_seconds: grantSeconds(hours) }
  }
  function place(row: Draft) {
    const chosen = row.workspace && workspace(row.workspace, defaults.workspace)
    const resource = chosen?.resource_id && registered(view).find(r => r.id === chosen.resource_id)
    return resource ? { ...chosen, resource_version: resource.version } : sent(chosen)
  }
  return {
    team_id: team.id,
    defaults: { ...fields, ...model, mode: 'new', workspace: sent(fields.workspace) },
    items: drafts.map(({ model, goal, instructions, rights, ...row }) => ({
      ...row, name: row.name.trim(), mode: row.mode ?? 'new', ...(row.mode !== 'fork' && model),
      ...(goal?.trim() && { goal: goal.trim() }), ...(rights && { grants: [grant(rights)] }),
      ...(instructions?.trim() && { overrides: { added_duties: linesOf(instructions) } }),
      workspace: place({ model, ...row }),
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
  const [defaults, setDefaults] = useState<Options>(kept?.defaults ?? { model: {}, workspace: { type: 'project' } })
  const [drafts, setDrafts] = useState<Draft[]>(kept?.drafts ?? [{ key: 'new', name: '', model: {} }])
  const state = useReview(view.project, () => leave())
  const { preview, save, edit, review, back } = state
  const [hub, create] = useState(false)
  const sequence = useRef(1 + Math.max(0, ...drafts.map(d => Number(d.key.split('-')[1]) || 0)))
  const leave = () => close(save.data ? undefined : { team: team.id, defaults, drafts })
  const supported = view.permission(team.id, 'preview_spawn')
  const [withPreview] = useState(supported.allowed)
  const changed = withPreview !== supported.allowed
  const [checked, record] = useState('')
  const versions = JSON.stringify([team.version, view.settings.version,
    drafts.map(d => view.roles.find(r => r.id === (d.role_id || defaults.role_id))?.version)])
  const stale = checked !== versions
  const valid = !changed && (withPreview || drafts.length === 1) && validChoice(defaults.model) && drafts.every(d => (!d.rights || d.rights.actions.length > 0) && (d.mode === 'fork' || validChoice(d.model)) &&
    !creationBlock(workspace(d.workspace, defaults.workspace), view.settings))
  const result = preview.data?.preview === true ? preview.data.items : undefined
  const matching = result && result.length === drafts.length &&
    drafts.every(d => result.some(r => r.key === d.key && r.parameters?.name === d.name.trim() &&
      r.expected && typeof r.expected === 'object' && !Array.isArray(r.expected)))
  // With every agent refused a launch would only leave failed records. With some, the rest still start.
  const refused = !!matching && result.every(row => row.error)
  const shared = drafts.length > 1
  const hasDefaults = !!(defaults.hub_id || defaults.role_id || defaults.start ||
    Object.keys(defaults.model).length || (defaults.workspace && defaults.workspace.type !== 'project'))
  const canCreate = view.permission(team.id, 'ops_graph').allowed
  const title = t('Launch')
  const heading = <h2>{title} · {view.project} · {team.name}</h2>
  const confirmed = save.data?.items?.map(item =>
    team.launches.flatMap(l => l.items).find(row => row.id === item.id && Number(row.version) >= Number(item.version)) ?? item)
  const confirmation = confirmed ? <div role="status">
    {confirmed.map(item => <div key={item.key}><ItemResult item={item} /><LaunchTerms view={view} item={item} /><WorkspaceUsers view={view} item={item} /></div>)}
  </div> : <>
    {preview.isPending && <p role="status">{t('Checking changes')}</p>}
    {preview.refusal && <p role="alert">{preview.refusal}</p>}
    {preview.isSuccess && !matching && <p role="alert">{t('Launch settings could not be verified. Preview again.')}</p>}
    {matching && result.map(item => <div key={item.key}>
      <ItemResult item={item} />
      <LaunchTerms view={view} item={item} />
      <p>{tc('ops', 'Start')} · {item.parameters.start === 'go' ? t('Start now') : t('Wait')}</p>
      <Place value={item.parameters.workspace} />
      <TemplateNames names={item.names} />
      <WorkspaceUsers view={view} item={item} />
    </div>)}
    {save.refusal && <p role="alert">{save.refusal}</p>}
    {save.isPending && <p role="status">{t('Saving')}</p>}
    {changed && <p role="alert">{supported.reason ?? t('Unavailable')}</p>}
    {stale && <p role="alert">{t('Settings changed after preview. Review again.')}</p>}
    {matching && !refused && edit && supported.allowed && !save.isPending && !stale
      ? <Confirm cancelLabel={t('Cancel')} text={t('Confirm the changes shown above')} action={title} busy={save.isPending}
        onYes={() => {
          const items = (edit.body.items as { key: string }[]).map(row => ({
            ...row, expected: result.find(r => r.key === row.key)?.expected,
          }))
          save.mutate({ ...edit, body: { ...edit.body, items } })
        }} onNo={save.isError ? leave : back} />
      : !save.isError && <Button onClick={back} disabled={preview.isPending || save.isPending}>{t('Back')}</Button>}
  </>
  if (hub) return <GraphEditor view={view} team={team} initial={{}} close={() => create(false)} />
  return <ReviewModal {...{ view, team, label: title, state, close: leave, heading, confirmation }}>
    {confirmed ? confirmation : <form noValidate className="flex flex-col gap-12" onChange={validation.clear}
      onSubmit={event => {
        event.preventDefault()
        if (!valid || save.isPending || !validation.validate(event.currentTarget, fieldName)) return
        const missing = drafts.find(d => !d.start && !defaults.start)
        if (missing) {
          const group = event.currentTarget.querySelector(`[data-launch="${missing.key}"]`)
          validation.reject(event.currentTarget, missing.key + '-start', [missing.name.trim(), tc('ops', 'Start'), t('Fill in this field.')].join(' · '))
          group?.querySelector<HTMLButtonElement>(`[role="radiogroup"][aria-label="${tc('ops', 'Start')}"] [role="radio"]`)?.focus()
          return
        }
        const body = packet(view, team, defaults, drafts)
        if (withPreview) {
          record(versions)
          review({ op: 'ops_spawn', body })
        } else {
          const item = body.items[0]
          save.mutate({ op: 'ops_spawn', body: { team_id: team.id, items: [
            { ...item, workspace: item.workspace ?? body.defaults.workspace },
          ] } })
        }
      }}>
      <fieldset className="flex flex-col gap-12 min-w-0" disabled={save.isPending || save.isError}>
        <div className="flex items-center gap-10 flex-wrap">
          {canCreate && <Button className="self-start" onClick={() => create(true)}>{t('New hub')}</Button>}
        </div>
        {(shared || hasDefaults) && <fieldset className="flex flex-col gap-10 min-w-0">
          <legend className="text-13 font-semibold pb-8">{t('Launch defaults')}</legend>
          <LaunchFields view={view} team={team} value={defaults} change={next => { validation.clear(); setDefaults(next) }} shared />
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
              {view.graph.works.length > 0 && <label className={FIELD_LABEL}>{t('Work')}
                <select className={FIELD} value={draft.work ?? ''} disabled={!!draft.goal?.trim()} onChange={e => update({ work: e.target.value || undefined })}>
                  <option value="">—</option>
                  {view.graph.works.map(w => <option key={w.id} value={w.id}>{w.goal} · {w.id}</option>)}
                </select>
              </label>}
            </div>
            <ContextFields view={view} value={draft} change={update} />
            <LaunchFields view={view} team={team} value={draft} change={update} defaults={defaults} />
            <label className={FIELD_LABEL}>{t('First assignment')}
              <textarea className={FIELD} rows={2} value={draft.goal ?? ''} disabled={!!draft.work} onChange={e => update({ goal: e.target.value })} /></label>
            <label className={FIELD_LABEL}>{t('Personal instructions')}
              <textarea className={FIELD} rows={2} value={draft.instructions ?? ''} onChange={e => update({ instructions: e.target.value })} /></label>
            <p className="text-12 text-secondary">{t('They are added to the instructions of the role.')}</p>
            <Switch label={t('Permissions for the new participant')} on={!!draft.rights}
              onChange={on => update({ rights: on ? { actions: [] } : undefined })} />
            {draft.rights && <>
              <GrantActions actions={draft.rights.actions} allowAnswers={false} setActions={actions => update({ rights: { ...draft.rights, actions } })} />
              {!draft.rights.actions.length && <p>{t('Choose at least one permission.')}</p>}
              <div className={FIELD_GRID}><GrantDuration hours={draft.rights.hours} field={validation.field(draft.key + '-hours')}
                change={hours => update({ rights: { ...draft.rights!, hours } })} /></div>
            </>}
            {shared && <Button className="self-start" onClick={() =>
              setDrafts(all => all.filter(row => row.key !== draft.key))}>{t('Remove')}</Button>}
          </fieldset>
        })}
        {withPreview && <Button className="self-start" onClick={() => setDrafts([...drafts, { key: 'new-' + sequence.current++, name: '', model: {} }])}>{t('Add agent')}</Button>}
      </fieldset>
      {validation.error}
      {changed && <p role="alert">{t('Team changed. Select the action again.')}</p>}
      {save.refusal && <p role="alert">{save.refusal}</p>}
      <div className="flex gap-8">
        <Button type="submit" variant="primary" disabled={!valid || save.isPending}>{withPreview ? t('Preview') : t('Confirm')}</Button>
      </div>
    </form>}
  </ReviewModal>
}
