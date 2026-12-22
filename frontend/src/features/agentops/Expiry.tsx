import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'

/** How long something lasts: hours from now, a date, or ∞. */
export interface Term { term: string; date: string }
export const NO_TERM: Term = { term: '', date: '' }

export const validTerm = ({ term, date }: Term) => !!term && (term !== 'date' || Number.isFinite(Date.parse(date)))

/** The moment the server keeps. Hours count from now, so ask for it once, when the command is made. */
export const expiresAt = ({ term, date }: Term) => term === '∞' ? null
  : new Date(term === 'date' ? date : Date.now() + Number(term) * 3600000).toISOString()

export function ExpiryFields({ value, change, allowForever = true }: {
  value: Term; change: (next: Term) => void; allowForever?: boolean
}) {
  return <>
    <label className={FIELD_LABEL}>{t('Duration')}<select className={FIELD} required value={value.term} onChange={e => change({ ...value, term: e.target.value })}>
      <option value="">{t('Choose')}</option>
      {[1, 2, 3, 4, 5].map(h => <option key={h} value={h}>{t('Hours')} · {h}</option>)}
      <option value="date">{t('Date and time')}</option>{allowForever && <option>∞</option>}
    </select></label>
    {value.term === 'date' && <label className={FIELD_LABEL}>{t('Date and time')}<input type="datetime-local" className={FIELD} required
      value={value.date} onChange={e => change({ ...value, date: e.target.value })} /></label>}
  </>
}
