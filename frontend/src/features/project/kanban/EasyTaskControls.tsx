import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from '../../../components/primitives'
import { t } from '../../../i18n/scope/project'
import { postJson } from '../../../lib/getJson'
import { OPERATOR_ACTOR } from '../types'
import { BOARD_KEY } from './boardData'
import type { TaskRow } from './model'

export function EasyTaskControls({ task }: { task: TaskRow }) {
  const client = useQueryClient()
  const change = useMutation({
    mutationFn: (intent: { marked: boolean } | { release: true }) =>
      postJson<{ task: TaskRow }>(`/api/tasks/${encodeURIComponent(task.id)}/easy`, { ...intent, actor: OPERATOR_ACTOR }),
    onSuccess: () => { void client.invalidateQueries({ queryKey: BOARD_KEY }) },
    onError: (error) => toast.error(error.message),
  })
  const row = change.data?.task ?? task
  const marked = Boolean(row.easy_at)

  return (
    <div className="flex items-center gap-6 flex-wrap text-11">
      <button type="button" aria-pressed={marked} title={t('Mark this task #easy')}
        disabled={change.isPending} className="rounded-pill border border-border-subtle px-8 py-2 aria-pressed:bg-selected"
        onClick={() => change.mutate({ marked: !marked })}>#easy</button>
      {row.easy_taken_by && (
        <>
          <span className="text-tertiary">{t('Taken by {agent}', { agent: row.easy_taken_by })}</span>
          <button type="button" className="underline" disabled={change.isPending}
            onClick={() => change.mutate({ release: true })}>{t('Clear claim')}</button>
        </>
      )}
    </div>
  )
}
