/**
 * Small pieces the board (../TasksKanban.tsx) and the task window
 * (TaskEditor.tsx) both draw.
 */

import { toast } from '../../../components/primitives'
import { CopyButton as SharedCopyButton } from '../../../components/CopyButton'
import type { Turn } from '../../tasks/turns'

/**
 * Two steps with one title, written in the same minute by the same hand,
 * fold into one task on the server. The clash is named before anything is
 * posted; null when every title is its own.
 */
export function stepClash(title: string, steps: string[]): string | null {
  const seen = new Set<string>()
  for (const raw of [title, ...steps]) {
    const t = raw.trim().toLowerCase()
    if (!t) continue
    if (seen.has(t)) return raw.trim()
    seen.add(t)
  }
  return null
}

export { PillGroup } from '../../../components/PillGroup'
import { t } from '../../../i18n/scope/project'
import { formatStamp } from '../../../utils/dateUtils'

/**
 * The operator's «think» mark: a task he thinks through himself, which no
 * agent starts, moves or finishes. The card's pill style; the × removes the
 * mark (only the operator can — the server refuses an agent).
 */
export function ThinkBadge({ at, onClear }: { at?: string; onClear?: () => void }) {
  const title = t('Yours to think through: agents do not start, move or finish it · since {date}', { date: formatStamp(at) })
  return (
    <span
      className="text-10 font-mono rounded-pill px-6 py-1 inline-flex items-center gap-2"
      style={{ color: 'var(--status-info)', backgroundColor: 'color-mix(in srgb, var(--status-info) 14%, transparent)' }}
      title={title}
    >
      {t('think')}
      {onClear && (
        <button
          type="button"
          onClick={(e) => { e.stopPropagation(); onClear() }}
          onKeyDown={(e) => e.stopPropagation()}
          aria-label={t('Remove the think mark')}
          title={t('Remove the think mark')}
          className="-mr-2 h-14 w-14 inline-flex items-center justify-center rounded-pill leading-none opacity-70 hover:opacity-100 focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"
        >
          ×
        </button>
      )}
    </span>
  )
}

/**
 * The rounds already asked — newest first and dimmed, under the box where
 * the next one is written. Read-only: an earlier round is what was said at
 * the time, and the agent's answer to it is already in the chat log.
 */
export function TurnHistory({ turns }: { turns: Turn[] }) {
  if (turns.length === 0) return null
  return (
    <div className="flex flex-col gap-10 mt-2">
      <div className="border-t border-border-default" />
      {[...turns].reverse().map((turn) => (
        <div key={turn.n} className="flex flex-col gap-2 opacity-55">
          <span className="text-10 font-mono text-tertiary">
            {t('turn')} {turn.n}{turn.date ? ` · ${turn.date}${turn.time ? ` ${turn.time}` : ''}` : ''}
          </span>
          <div className="text-12 text-secondary leading-snug whitespace-pre-wrap max-h-[9rem] overflow-auto">
            {turn.text}
          </div>
        </div>
      ))}
    </div>
  )
}

/** Copy-to-clipboard button with a 1.2s confirmation state. */
export function CopyButton({
  text, label, big,
}: {
  text: string
  label: string
  big?: boolean
}) {
  return (
    <SharedCopyButton
      text={text}
      title={t('Copy: {what}', { what: label })}
      onFailed={() => toast.error(t('Could not copy: {what}', { what: label }), {
        description: t('The browser blocked the clipboard.'),
      })}
      className={`shrink-0 inline-flex items-center justify-center rounded-input text-tertiary hover:text-primary hover:bg-hover transition-colors ${
        big ? 'h-20 w-20' : 'h-16 w-16'
      }`}
    />
  )
}
