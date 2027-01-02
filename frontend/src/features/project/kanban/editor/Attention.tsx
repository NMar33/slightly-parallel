/**
 * How much of the operator's attention a task asks. Set at once, like the
 * #easy mark, not with the window's Save: the server keeps it as an
 * assessment of its own and answers with the level that holds, which can
 * stay higher than the one picked (a task marked «think» is critical).
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { PillGroup } from '../../../../components/PillGroup'
import { toast } from '../../../../components/primitives'
import { t } from '../../../../i18n/scope/project'
import { fail, newRequestId, postJson } from '../../../../lib/getJson'
import { fetchTaskRow } from '../../../calendar/tasks'
import { OPERATOR_ACTOR } from '../../types'
import { effectiveAttentionOf, type HumanAttention } from '../fourD'
import type { TaskRow } from '../model'

const LEVEL_WORD: Record<HumanAttention, string> = { internal: 'Internal', may_need: 'May need', critical: 'Critical' }
const LEVELS = (['internal', 'may_need', 'critical'] as const).map((level) => [level, LEVEL_WORD[level]] as const)

export function AttentionField({ task }: { task: TaskRow }) {
  const client = useQueryClient()
  // The level also moves from outside this field (the window's own select, an undo, the think mark), and the
  // row the window was opened with does not follow: under `tasks`, this one does. It starts from that row and is
  // read when something changes, not on opening.
  const key = ['tasks', 'attention', task.id]
  const row = useQuery({
    queryKey: key, queryFn: ({ signal }) => fetchTaskRow(task.id, signal), retry: false, initialData: task, staleTime: Infinity, gcTime: 0,
  }).data
  const value = effectiveAttentionOf(row)
  const change = useMutation({
    mutationFn: (level: HumanAttention) => postJson<{ effective_human_attention?: HumanAttention }>(
      `/api/tasks/${encodeURIComponent(task.id)}/assess`, { human_attention: level, actor: OPERATOR_ACTOR, request_id: newRequestId() }),
    onSuccess: async (answer, asked) => {
      const holds = answer.effective_human_attention ?? asked
      await client.cancelQueries({ queryKey: key })
      client.setQueryData<TaskRow>(key, (old) => ({ ...(old ?? task), effective_human_attention: holds }))
      if (holds !== asked) toast(t('The attention level stays {level}', { level: LEVEL_WORD[holds] }))
      void client.invalidateQueries({ queryKey: ['tasks'] })
    },
    onError: fail,
  })
  return (
    <PillGroup label={t('Human attention')} value={value} options={LEVELS} clearable={false} disabled={Boolean(task.archived_at)}
      // Not disabled while a change is on its way: the focused button would lose the keyboard.
      onChange={(level) => { if (level !== value && !change.isPending) change.mutate(level as HumanAttention) }} />
  )
}
