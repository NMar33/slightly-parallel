/*
 * The task window's status row: the column chips and the auto / evidence
 * ticks of the agent-done loop. Moved out of TaskEditor.tsx; the window
 * owns the state.
 */

import { PillGroup } from '../../../../components/PillGroup'
import { t } from '../../../../i18n/scope/project'

const STATUS_OPTS = [
  { k: 'unclassified', label: t('Unclassified') },
  { k: 'backlog',      label: t('Backlog') },
  { k: 'next',         label: t('Next') },
  { k: 'agent',         label: t('From agents') },
  { k: 'todo',          label: t('To do') },
  { k: 'parked',        label: t('To do · parked') },
  { k: 'review-later',  label: t('Review later') },
  { k: 'doing',         label: t('Doing') },
  { k: 'review',        label: t('Review') },
  { k: 'done',          label: t('Done') },
  { k: 'done-archived', label: t('Done archived') },
]

/** Kept by old tasks only: To do and its queue (P1 · P2 · P3) took their place. */
const RETIRED = new Set(['backlog', 'next'])

/** A status as the window's row names it. */
export const statusLabel = (status: string): string => STATUS_OPTS.find((o) => o.k === status)?.label ?? status

export function StatusRow({ status, stored, setStatus, autoManage, setAutoManage, evidenceRequired, setEvidenceRequired }: {
  status: string
  /** The status the task was opened with. */
  stored?: string
  setStatus: (s: string) => void
  autoManage: boolean
  setAutoManage: (v: boolean) => void
  evidenceRequired: boolean
  setEvidenceRequired: (v: boolean) => void
}) {
  // A task that still holds a retired status shows it: a save of something else does not move it unseen, and a
  // misclick can be taken back.
  const options = STATUS_OPTS.filter(({ k }) => !RETIRED.has(k) || k === status || k === stored)
  return (
    <div className="flex flex-wrap gap-4">
      <PillGroup label={t('Status')} value={status} onChange={setStatus}
        options={options.map(({ k, label }) => [k, label])} clearable={false} wrap />
      <span className="mx-4 w-px self-stretch bg-border-subtle" aria-hidden />
      <label className="inline-flex items-center gap-4 px-6 text-11 font-mono text-secondary cursor-pointer" title={t('When an agent reports done: move to Review. When off: show a badge.')}>
        <input type="checkbox" checked={autoManage} onChange={(e) => setAutoManage(e.target.checked)} className="accent-[var(--brand)]" />
        {t('auto')}
      </label>
      <label className="inline-flex items-center gap-4 px-6 text-11 font-mono text-secondary cursor-pointer" title={t('An agent that reports this task done is asked for proof, text and screenshots, as the evidence prompt below says.')}>
        <input type="checkbox" checked={evidenceRequired} onChange={(e) => setEvidenceRequired(e.target.checked)} className="accent-[var(--brand)]" />
        {t('evidence')}
      </label>
    </div>
  )
}
