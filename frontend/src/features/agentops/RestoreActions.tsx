import { t } from '../../i18n/scope/aqua'
import type { RestoreResult, RestoreRow } from '../aqua/app/api'
import { known, label, replacementLabel } from './Display'

function skipReason(reason?: RestoreResult['reason']) {
  if (reason === 'replaced') return label('participant_replaced')
  if (reason === 'membership_unavailable') return t('Could not verify team membership')
  if (reason === 'not_member') return t('Not an active team member')
  return t('Unknown')
}

export function restoreCaption(row: RestoreRow | undefined, result: RestoreResult | { status: 'pending' }, enabled: boolean) {
  const mark = enabled && replacementLabel(row?.replacement)
  if (result.status !== 'skipped') return mark
  if (!enabled) return t('Skipped')
  const reason = result.reason === 'replaced' && mark ? mark : skipReason(result.reason)
  return t('skipped: {reason}', { reason })
}

/** A refused workspace comes as a code, any other failure in words. */
export const restoreError = (error?: string) => known(error) ?? error

export function RestoreActions({ rows, running, onRun, onActive }: {
  rows: RestoreRow[]; running: boolean; onRun: () => void; onActive: () => void
}) {
  const known = rows.every(row => typeof row.active_member === 'boolean')
  const skipped = rows.filter(row => !row.active_member)
  const count = rows.length - skipped.length
  return <>
    <div className="flex flex-wrap gap-6">
      <button type="button" className="aq-btn solid" disabled={running} onClick={onRun}>{t('Restore all')} · {rows.length}</button>
      {known && <button type="button" className="aq-btn line" style={{ height: "auto", minHeight: 24, whiteSpace: "normal" }} disabled={running || !count} onClick={onActive}>
        {t('Restore only active team members')} · {count}
      </button>}
    </div>
    {!known && <span className="text-12 aq-ink2">{skipReason('membership_unavailable')}</span>}
    {known && skipped.length > 0 && <details className="text-12 aq-ink2">
      <summary className="cursor-pointer">{t('Skipped when restoring active members only')} · {skipped.length}</summary>
      {skipped.map(row => <div className="break-words" key={row.id}>
        {row.label || row.id} · {replacementLabel(row.replacement) || skipReason('not_member')}
      </div>)}
    </details>}
  </>
}
