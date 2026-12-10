import { useMemo } from 'react'

import { lineDiff } from '../prompts/diff'
import type { Facts, Version } from './data'
import { t, tn } from '../../i18n/scope/system'

export function factWords(f: Facts): string[] {
  const out: string[] = []
  out.push(f.follow_ups === 0 ? t('no follow-ups') : tn(f.follow_ups, '{n} follow-up', '{n} follow-ups'))
  out.push(tn(f.session_turns, '{n} turn', '{n} turns'))
  if (f.minutes) out.push(t('{n} min of agent work', { n: f.minutes }))
  if (f.reply_words) out.push(t('{n}-word reply', { n: f.reply_words }))
  const made = Object.entries(f.produced ?? {})
  if (made.length) out.push(made.map(([k, n]) => `${n} ${t(k)}`).join(', '))
  return out
}

export function VersionDiff({ before, after, limit = 30 }: { before: Version; after: Version; limit?: number }) {
  const rows = useMemo(
    () => lineDiff(before.text, after.text).filter((r) => r.type !== 'same'),
    [before.text, after.text],
  )
  if (!rows.length) return <p className="text-11 text-tertiary">{t('No change in the text.')}</p>
  return (
    <pre className="text-11 font-mono rounded-input border border-border-subtle bg-base p-8 overflow-x-auto">
      {rows.slice(0, limit).map((r, i) => (
        <div key={i} className={r.type === 'add' ? 'text-brand' : 'text-tertiary line-through'}>
          {r.type === 'add' ? '+ ' : '- '}{r.text || ' '}
        </div>
      ))}
      {rows.length > limit && <div className="text-tertiary">… {rows.length - limit} more lines</div>}
    </pre>
  )
}
