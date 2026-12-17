import { LABEL } from '../../../components/ui'
import { locale, t } from '../../../i18n/scope/notes'
import { useMarks } from './env'
import type { Note } from './model'

/**
 * The operator's answers and ticks on a question or line that a later
 * version of the note no longer has (backend notecarry.py): shown, not lost,
 * each with the question as it read in that version and what was picked.
 */
export function EarlierAnswers({ note }: { note: Note }) {
  const rows = (useMarks().earlier ?? []).filter((e) => e.note_id === note.id)
  if (!rows.length) return null
  return (
    <div data-block="earlier" className="rounded-card border border-border-subtle bg-surface px-12 py-10 flex flex-col gap-8 min-w-0">
      <span className={LABEL}>{t('Your answers to earlier versions')}</span>
      <ul className="m-0 p-0 list-none flex flex-col gap-8">
        {rows.map((e) => (
          <li key={`${e.kind}:${e.item}:${e.version}`} className="min-w-0 border-l border-border-strong pl-8 flex flex-col gap-2">
            <div className="flex flex-wrap items-baseline gap-x-6 text-11 text-tertiary">
              <span className="font-mono">{t('answer to v{v}', { v: e.version })}</span>
              {e.section && <span className="break-words min-w-0">{e.section}</span>}
              <time dateTime={e.at} className="font-mono">
                {new Date(e.at).toLocaleString(locale(), { dateStyle: 'medium', timeStyle: 'short' })}
              </time>
            </div>
            {e.kind === 'answer' ? (
              <>
                <span className="text-13 text-primary break-words">{e.question}</span>
                <span className="text-13 text-secondary break-words">
                  <span className="font-mono text-11 text-brand mr-6">{e.answer.number}</span>{e.answer.option}
                </span>
              </>
            ) : (
              <span className="text-13 text-primary break-words">
                {e.value ? t('ticked: {text}', { text: e.text }) : t('unticked: {text}', { text: e.text })}
              </span>
            )}
          </li>
        ))}
      </ul>
    </div>
  )
}
