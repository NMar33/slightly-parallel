/**
 * Who works on a task and where it belongs: the parent it is part of, how
 * far its subtasks are, and each agent on it now with its role, branch,
 * commit and critic round. The task window draws it on every tab; a task
 * with none of it draws nothing.
 */

import { LABEL } from '../../../../components/ui'
import { t } from '../../../../i18n/scope/project'
import { activeParticipants, participantName, shortOwner, shortSha, subtasksOf, type TaskTeamFields } from '../fourD'

export function TaskTeam({ task, onOpen }: { task: TaskTeamFields; onOpen?: (taskId: string) => void }) {
  const parent = task.part_of?.trim()
  const subtasks = subtasksOf(task)
  const team = activeParticipants(task)
  if (!parent && !subtasks && !team.length) return null
  return (
    <div className="flex flex-col gap-4 min-w-0 text-11 font-mono text-secondary" data-task-team>
      {(parent || subtasks) && (
        <div className="flex items-center gap-12 flex-wrap">
          {parent && (
            <span className="inline-flex items-center gap-6">
              <span className={LABEL}>{t('Part of')}</span>
              <button type="button" disabled={!onOpen} onClick={() => onOpen?.(parent)} className="text-primary hover:text-brand" title={t('Open the parent task')}>{parent}</button>
            </span>
          )}
          {subtasks && (
            <span className="inline-flex items-center gap-6">
              <span className={LABEL}>{t('Subtasks')}</span>
              <span className="tabular" title={t('{done} of {total} done, {active} in work', { ...subtasks })}>{subtasks.done}/{subtasks.total}</span>
            </span>
          )}
        </div>
      )}
      {team.length > 0 && (
        <ul aria-label={t('Agents on the task')} className="m-0 p-0 list-none flex flex-col gap-2">
          {team.map((p) => {
            const engine = [p.model, p.effort].filter(Boolean).join(' ')
            return (
              <li key={`${p.slot}:${p.agent_id}`} className="flex items-baseline gap-8 flex-wrap min-w-0" data-participant={p.agent_id}>
                <span className="text-primary" title={p.agent_id}>{participantName(p)}</span>
                {p.slot?.trim() && <span className="text-tertiary">{shortOwner(p.agent_id)}</span>}
                <span>{[p.role, p.substage === p.role ? '' : p.substage].filter(Boolean).join(' · ')}</span>
                {engine && <span className="text-tertiary">{engine}</span>}
                {p.branch && <span className="break-all" title={p.worktree || undefined}>⎇ {p.branch}</span>}
                {p.sha && <span className="text-tertiary" title={p.sha}>{shortSha(p.sha)}</span>}
                {!!p.critic_round && <span title={t('Critic round {n}', { n: p.critic_round })}>R{p.critic_round}</span>}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
