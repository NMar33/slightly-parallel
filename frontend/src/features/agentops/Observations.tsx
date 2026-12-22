import { t } from '../../i18n/scope/aqua'
import { relativeTime } from '../../utils/dateUtils'
import { label } from './Display'
import type { HelperRecords } from './helperRecords'

export function Observations({ helpers }: { helpers: HelperRecords }) {
  return <details>
    <summary className="cursor-pointer text-secondary">{t('Internal helpers')}</summary>
    {helpers.enabled !== undefined && <p>{t('Internal review')} · {helpers.enabled ? t('On') : t('Off')}</p>}
    {helpers.count !== undefined && <p>{t('Internal reviewers')} · {helpers.count}</p>}
    {helpers.records.map(({ intent, goal, facts }) => <div key={intent.id} className="mt-6 break-words">
      <strong>{label('declared')} · {intent.purpose}</strong>
      <p>{t('Work')} · {goal} · {intent.work}</p>
      <p>{t('Role')} · {intent.role} × {intent.count} · {t('Round')} · {intent.round}</p>
      <p>{t('Model')} · {intent.model || t('Unknown')}</p>
      {facts.map(f => <p key={f.id}>
        {label(f.source === 'cli' ? 'observed' : f.source)}
        {f.source !== 'parent' && f.fact && ' · ' + f.fact}
        {' · '}<time title={f.at} dateTime={f.at}>{relativeTime(new Date(f.at))}</time>
      </p>)}
      {!facts.some(f => f.source === 'cli') && <p>{t('CLI data')} · {t('Unknown')}</p>}
    </div>)}
  </details>
}
