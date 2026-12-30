import { useState } from 'react'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { Switch } from '../../components/Switch'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { FREE_CHOICE_RE } from '../settings/autosave'
import { useCommand } from './commands'
import { label as fieldLabel } from './Display'
import { ActionModal, CommandError } from './GraphReview'
import { FreeChoice, ModelFields, validChoice } from './ModelFields'
import type { ProjectView, TeamView } from './view'

/** Offered for the branch. It counts only once someone puts it in and saves. */
const BRANCH_SAMPLE = 'batch/{team}/{task}'
const FOLDER_SAMPLE = '{team}-{task}'
/** The same values as VALUES in backend/agentops/naming.py. */
const NAME_VALUES = '{agent}, {team}, {task}'

export type SettingTarget = 'registry' | 'project' | 'team' | 'tier'

export function SettingsEditor({ view, target, team, close }: {
  view: ProjectView; target: SettingTarget; team?: TeamView; close: () => void
}) {
  const [base] = useState(view.settings)
  const [version] = useState(team?.version)
  const [enabled, setEnabled] = useState(!!base.registry)
  const [create, setCreate] = useState(base.create_roots?.join('\n') ?? '')
  const [scan, setScan] = useState(base.scan_roots?.join('\n') ?? '')
  const initialInterval = String(base.scan_interval_minutes ?? 60)
  const initialDelay = String(base.escalation_minutes ?? 60)
  const [interval, setIntervalMinutes] = useState(initialInterval)
  const [delay, setDelay] = useState(initialDelay)
  const [ref, setRef] = useState(base.base ?? '')
  const [branchNames, nameBranches] = useState(base.branch_template ?? '')
  const [folderNames, nameFolders] = useState(base.path_template ?? '')
  const roots = (text: string) => text.split('\n').map(s => s.trim()).filter(Boolean)
  const [tier, setTier] = useState('')
  const tiers = Object.keys(base.tiers ?? {})
  const [value, change] = useState((target === 'team' ? team?.defaults : target === 'tier' ? {} : base.model_defaults) ?? {})
  const command = useCommand(view.project)
  const permission = target === 'team' && team ? view.permission(team.id, 'ops_graph') : view.permission('project', 'ops_config')
  const valid = target === 'registry' || (validChoice(value) &&
    (target !== 'tier' || (!!value.model && !!value.cli && FREE_CHOICE_RE.test(tier))))
  function submit() {
    if (!permission.allowed || !valid || command.isPending) return
    if (target === 'team') {
      if (team) command.mutate({ op: 'ops_graph', body: { expected_version: version, team_id: team.id, model_defaults: value } }, { onSuccess: close })
      return
    }
    const settings = target === 'registry'
      ? { registry: enabled, create_roots: roots(create), scan_roots: roots(scan), base: ref.trim() || null,
        ...(interval !== initialInterval && { scan_interval_minutes: interval ? Number(interval) : null }),
        ...(branchNames !== (base.branch_template ?? '') && { branch_template: branchNames.trim() || null }),
        ...(folderNames !== (base.path_template ?? '') && { path_template: folderNames.trim() || null }),
        ...(delay !== initialDelay && { escalation_minutes: delay ? Number(delay) : null }) }
      : target === 'tier' ? { tiers: { ...base.tiers, [tier]: value } } : { model_defaults: value }
    command.mutate({ op: 'ops_config', body: { settings, expected_version: base.version } }, { onSuccess: close })
  }
  const label = target === 'registry' ? 'Registry' : target === 'tier' ? t('Tiers') : t('Default model')
  function pick(name: string) {
    setTier(name)
    change(base.tiers?.[name] ?? {})
  }
  return <ActionModal label={label} busy={command.isPending} close={close} heading={<>
    <h2>{label} · {target === 'team' ? team?.name : view.project}</h2>
  </>}>
    {target === 'registry' ? <>
      <Switch label="Registry" on={enabled} onChange={setEnabled} />
      {enabled && <p>{t('Register branches, worktrees, folders and environments you need to keep track of. Skip temporary files and one-off scripts. Releasing a resource leaves it on disk.')}</p>}
      <div className={`${FIELD_GRID} items-end`}>
        <label className={`${FIELD_LABEL} col-span-full`}>{t('Creation roots')}<textarea className={FIELD} value={create}
          onChange={e => setCreate(e.target.value)} /></label>
        <p className="col-span-full text-12 text-secondary">{t('The folder where copies of the project appear. For example, /home/user/copies')}</p>
        <label className={`${FIELD_LABEL} col-span-full`}>{t('Scan roots')}<textarea className={FIELD} value={scan}
          onChange={e => setScan(e.target.value)} /></label>
        <p className="col-span-full">{t('One path per line')}</p>
        {!roots(scan).length && <p className="col-span-full">{t('No scan performed')}</p>}
        <label className={FIELD_LABEL}>{fieldLabel('scan_interval_minutes')}
          <input className={FIELD} type="number" min={0} value={interval} onChange={e => setIntervalMinutes(e.target.value)} /></label>
        <p className="col-span-full">{t('Set the interval to zero to stop automatic scans. Only scan roots are checked.')}</p>
        <label className={FIELD_LABEL}>{fieldLabel('escalation_minutes')}
          <input className={FIELD} type="number" min={1} value={delay} onChange={e => setDelay(e.target.value)} /></label>
        <label className={FIELD_LABEL}>{t('Base revision')} <input className={FIELD} value={ref} onChange={e => setRef(e.target.value)} /></label>
        <p className="col-span-full text-12 text-secondary">{t('The branch or commit copies are made from. For example, main')}</p>
        <div className="col-start-1 col-span-2 flex items-end gap-8">
          <label className={`${FIELD_LABEL} flex-1`}>{t('Branch template')} <input className={FIELD} value={branchNames} onChange={e => nameBranches(e.target.value)} /></label>
          {!branchNames && <Button onClick={() => nameBranches(BRANCH_SAMPLE)}>{t('Insert')} · {BRANCH_SAMPLE}</Button>}
        </div>
        <div className="col-start-1 col-span-2 flex items-end gap-8">
          <label className={`${FIELD_LABEL} flex-1`}>{t('Folder template')} <input className={FIELD} value={folderNames} onChange={e => nameFolders(e.target.value)} /></label>
          {!folderNames && <Button onClick={() => nameFolders(FOLDER_SAMPLE)}>{t('Insert')} · {FOLDER_SAMPLE}</Button>}
        </div>
        <p className="col-span-full">{t('You can use {values}', { values: NAME_VALUES })}</p>
      </div>
    </> : <>
      {target === 'tier' && <>
        {tiers.length > 0 && <PillGroup label={t('Tiers')} wrap value={tier} onChange={pick} options={tiers.map(name => [name, name])} />}
        <FreeChoice label={t('Tier')} options={tiers} value={tier} change={name => {
          if (tiers.includes(name)) pick(name)
          else setTier(name)
        }} />
      </>}
      <ModelFields value={value} change={change} clis={view.clis} tiers={target === 'tier' ? undefined : tiers} />
    </>}
    <CommandError command={command} />
    <Button className="self-start" variant="primary" onClick={submit} disabled={!permission.allowed || !valid || command.isPending}>{t('Save changes')}</Button>
    {!permission.allowed && <p>{permission.reason ?? t('Unavailable')}</p>}
  </ActionModal>
}
