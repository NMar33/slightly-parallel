import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { useReview } from './commands'
import { ReviewModal } from './GraphReview'
import { RoleFields } from './RoleFields'
import { validChoice } from './ModelFields'
import type { ProjectView, RoleOption } from './view'

export function RoleEditor({ view, role, close }: {
  view: ProjectView; role?: RoleOption; close: () => void
}) {
  const [base] = useState(role)
  const [name, rename] = useState(base?.name ?? '')
  const [fields, change] = useState(base?.fields ?? {})
  const state = useReview(view.project, close)
  const { review } = state
  const access = view.permission('project', 'catalog')
  function prepare(restore: boolean) {
    if (!access.allowed) return
    const values = Object.fromEntries(Object.entries(fields).filter(([, value]) => value != null && value !== ''))
    const catalog = restore ? { role_id: base?.id, restore_version: 1 }
      : { role_id: base?.id, name: name.trim(), fields: values }
    review({ op: 'ops_access', body: { catalog, expected_version: base?.version } })
  }
  const title = base ? t('Edit role') : t('Create role')
  return <ReviewModal label={title} state={state} view={view} close={close} heading={<>
    <h2>{title} {base && ' · ' + base.name + ' · ' + t('Version') + ' ' + base.version}</h2>
    <p>{t('Saving a template leaves current assignments and permissions unchanged.')}</p>
  </>}>
    <label className={FIELD_LABEL}>{t('Name')} <input className={FIELD} value={name} onChange={e => rename(e.target.value)} /></label>
    <RoleFields values={fields} template={fields} change={change} clis={view.clis} tiers={Object.keys(view.settings.tiers ?? {})} />
    <div className="flex flex-wrap gap-8">
      <Button variant="primary" disabled={!access.allowed || !name.trim() || !validChoice(fields)}
        onClick={() => prepare(false)}>{t('Review changes')}</Button>
      {base && base.version > 1 && <Button disabled={!access.allowed} onClick={() => prepare(true)}>{t('Restore original version')}</Button>}
    </div>
    {!access.allowed && <p>{access.reason ?? t('Unavailable')}</p>}
  </ReviewModal>
}
