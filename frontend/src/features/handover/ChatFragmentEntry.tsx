import { ExternalLink } from 'lucide-react'
import { Link } from 'react-router-dom'

import { Badge } from '../../components/primitives/Badge'
import { t } from '../../i18n/scope/handover'
import { FragmentDepthBody } from '../chats/ChatMemoryPanel'
import { formatTurnsRange } from '../chats/chatMarkup'
import { brief, nodeKey, shortAgent, type ChatFragmentEntryView, type TaskItemCommentView } from './contract'
import { useNodeComment } from './desk'

function chatTurnLink(project: string, entry: ChatFragmentEntryView, turn?: number): string {
  const qs = new URLSearchParams()
  if (project) qs.set('project', project)
  if (entry.agent_id) qs.set('agent', entry.agent_id)
  if (entry.session_id) qs.set('sel', entry.session_id)
  const targetTurn = turn ?? entry.turns[0]
  if (targetTurn != null) qs.set('turn', String(targetTurn))
  return `/chats#${qs.toString()}`
}

/**
 * Renders a `kind === 'chat_fragment'` item inline inside TaskWindow's existing
 * Task Thread list, with depth switching (log / quotes / highlights), per-item
 * Full expand via GET /api/chats/{agent_id}/memory, and a jump link to the
 * original chat turn.
 */
export function ChatFragmentEntry({
  taskId,
  project,
  entry,
  comments,
}: {
  taskId: string
  project: string
  entry: ChatFragmentEntryView
  comments: TaskItemCommentView[]
}) {
  const stamp = (entry.created_at || entry.at || '').slice(0, 16).replace('T', ' ')
  const comment = useNodeComment({
    taskId,
    target_key: nodeKey.entry(entry.entry_id),
    target_label: t('Fragment {id}', { id: entry.fragment_id }),
    entry_id: entry.entry_id,
  })
  const turnsLabel = formatTurnsRange(entry.turns)
  const jumpHref = chatTurnLink(project, entry)

  return (
    <li className="flex flex-col gap-6 min-w-0 border-l border-brand/40 pl-12" data-entry={entry.entry_id} data-chat-fragment={entry.fragment_id}>
      <div className="flex items-center gap-6 flex-wrap min-w-0">
        <Badge tone="info">{t('Chat fragment')}</Badge>
        <span className="text-11 font-mono text-primary">{entry.fragment_id}</span>
        {entry.topic_id && <span className="text-10 font-mono text-tertiary">{entry.topic_id}</span>}
        <span className="text-11 font-mono text-secondary">★{entry.importance_effective}</span>
        <span className="text-11 font-mono text-tertiary min-w-0 break-words">
          {[shortAgent(entry.agent_id), turnsLabel ? `#${turnsLabel}` : '', stamp].filter(Boolean).join(' · ')}
        </span>
        {entry.operator_tags.map((tag) => (
          <span key={tag} className="px-4 py-0.5 rounded-pill bg-brand-glow text-10 font-mono text-brand">#{tag}</span>
        ))}
        {entry.cores.map((cid) => (
          <span key={cid} className="px-4 py-0.5 rounded-pill border border-border-subtle bg-base text-10 font-mono text-secondary">{cid}</span>
        ))}
        <Link
          to={jumpHref}
          className="inline-flex items-center gap-4 text-10 font-mono text-brand hover:underline"
          data-fragment-chat-link={entry.fragment_id}
        >
          <ExternalLink size={10} aria-hidden /> {t('Open in chat')}
        </Link>
        <span className="ml-auto" />
        {comment.button}
      </div>

      <FragmentDepthBody
        agentId={entry.agent_id}
        project={project}
        fragment={{
          id: entry.fragment_id,
          turns: entry.turns,
          log: entry.log,
          quotes: entry.quotes,
          highlights: entry.highlights,
          tokens_est: entry.tokens_est,
        }}
      />

      {comments.length > 0 && (
        <ul className="m-0 p-0 list-none flex flex-col gap-2" data-sent-comments>
          {comments.map((row) => (
            <li key={row.comment_id} className="text-13 text-primary break-words">
              <span className="text-11 text-tertiary">{brief(row.target_label, 48)}: </span>
              {row.comment}
            </li>
          ))}
        </ul>
      )}
      {comment.panel}
    </li>
  )
}
