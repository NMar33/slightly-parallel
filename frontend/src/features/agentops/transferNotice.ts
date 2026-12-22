import type { QueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { t } from '../../i18n/scope/aqua'
import { qk, type SnapshotResponse } from '../../lib/api'
import { agentLabel } from '../../utils/agentLabel'

export interface TransferNotice {
  workspace_transferred_to?: string
}

export function notifyTransfer(client: QueryClient, { workspace_transferred_to: id }: TransferNotice) {
  if (!id) return
  const agent = client.getQueryData<SnapshotResponse>(qk.snapshot())?.agents?.find(a => a.agent_id === id)
  toast.warning(t('Workspace transferred to {owner}. Another participant is working there.', {
    owner: agent ? agentLabel(agent) : id,
  }))
}
