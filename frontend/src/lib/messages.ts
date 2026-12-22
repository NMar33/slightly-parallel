import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef } from 'react'
import { scoped } from '../i18n'
import { newRequestId, postJson } from './getJson'
import { waitingReason, type WaitingMessage } from './waitingMessages'

const { t } = scoped('messages')

/** How a message reaches its chat, as Delivery in backend/agentops/contract.py. */
export const DELIVERY = ['normal', 'soft', 'hard'] as const
export type Delivery = typeof DELIVERY[number]

const modes: Record<Delivery, readonly [() => string, () => string]> = {
  normal: [() => t('Ordinary'), () => t('Wakes the agent when its input is free.')],
  soft: [() => t('Without waking (Soft)'), () => t('Waits for the agent’s next turn and never wakes it.')],
  hard: [() => t('Urgent (Hard)'), () => t('Tries to reach an agent that looks stuck. Its draft is kept, and CLI questions are never answered for you.')],
}

export const deliveryLabel = (mode: Delivery) => modes[mode][0]()
export const deliveryHint = (mode: Delivery) => modes[mode][1]()

/** A soft message waits by design. Any other has something in its way. */
export const whyWaiting = (mode: Delivery, reason: WaitingMessage['reason']) =>
  mode === 'soft' ? deliveryHint('soft') : waitingReason(reason)

export interface SentMessage {
  /** How it reached the chat. Empty while it waits. */
  delivered_via?: string
  message: { id: string; wait_reason?: WaitingMessage['reason'] | '' }
}

/** Send the operator's message to one chat. A lost answer may hide a sent message,
 *  so the same words in the same mode go again under the same request ID and arrive once. */
export function useSendMessage(to: string) {
  const client = useQueryClient()
  const attempt = useRef({ text: '', delivery: 'normal', id: '' })
  return useMutation({
    mutationFn: ({ text, delivery }: { text: string; delivery: Delivery }) => {
      if (!attempt.current.id || attempt.current.text !== text || attempt.current.delivery !== delivery) {
        attempt.current = { text, delivery, id: newRequestId() }
      }
      return postJson<SentMessage>('/api/messages', { to, text, request_id: attempt.current.id,
        ...(delivery !== 'normal' && { delivery }) })
    },
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: ['messages'] }),
  })
}
