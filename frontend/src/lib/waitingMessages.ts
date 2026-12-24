import { useQuery } from '@tanstack/react-query'
import { getJson } from './getJson'
import { scoped } from '../i18n'
import type { Delivery } from './messages'

const { t, tn } = scoped('messages')
const WAITING_POLL_MS = 5_000
const reasons = {
  hard_busy: [() => t('The AgentOps journal is busy or unavailable.'), () => t('Wait for the next delivery attempt.')],
  hard_unavailable: [() => t('Urgent delivery is unavailable.'), () => t('Check team mode, the permission and the agent’s project membership.')],
  startup: [() => t('The agent is waiting for an answer to its startup question.'), () => t('Answer the question in the recipient’s terminal.')],
  permission: [() => t('The agent is waiting for operator permission.'), () => t('Approve or cancel the request in the recipient’s terminal.')],
  action: [() => t('The agent is waiting for action in agy.'), () => t('Answer or close the prompt in the recipient’s terminal.')],
  draft: [() => t('The input line is not empty.'), () => t('Send or clear the draft.')],
  copy: [() => t('The terminal is in copy mode.'), () => t('Exit copy mode.')],
  busy: [() => t('Terminal input is busy.'), () => t('Let input settle, or open the recipient’s inbox.')],
  unreadable: [() => t('The input line cannot be read.'), () => t('Close any open menu or use the recipient’s inbox.')],
  unsafe: [() => t('The terminal cannot be used safely.'), () => t('Use the recipient’s next prompt or inbox.')],
  terminal: [() => t('The chat has no suitable live terminal.'), () => t('Open the chat or its inbox.')],
  codex: [() => t('Codex could not accept the message.'), () => t('Open the Codex chat or its inbox.')],
  codex_offline: [() => t('The local Codex connection is unavailable.'), () => t('Open Codex or use the recipient’s next prompt.')],
  codex_thread: [() => t('The Codex chat cannot be verified in a loaded thread.'), () => t('Open the recipient’s Codex chat.')],
  confirm: [() => t('The earlier send has not been confirmed.'), () => t('Check the recipient’s chat or inbox.')],
  inbox: [() => t('This message needs the recipient’s prompt or inbox.'), () => t('Open the chat or its inbox.')],
  pending: [() => t('Delivery is still pending.'), () => t('Use the recipient’s next prompt or inbox.')],
  // The recipient's tab stands still (backend stall.py): the sender is told why.
  stall_not_running: [() => t('Waiting for delivery: the recipient’s program is not running.'), () => t('Resume the chat in its tab.')],
  stall_signin: [() => t('Waiting for delivery: the recipient waits for sign-in.'), () => t('Sign in in the recipient’s terminal.')],
  stall_question: [() => t('Waiting for delivery: the recipient’s program asks a question.'), () => t('Answer it in the recipient’s terminal.')],
  stall_offline: [() => t('Waiting for delivery: there is no network.'), () => t('Check the network; the agents go on when it is back.')],
  stall_draft_stuck: [() => t('Waiting for delivery: a draft could not be moved cleanly.'), () => t('Send or clear the draft, or check draft delivery settings.')],
  stall_asleep: [() => t('Waiting for delivery: the recipient sleeps.'), () => t('Wake it with a line in its terminal.')],
  undelivered: [() => t('Not delivered: the recipient cannot be reached.'), () => t('Open the chat; its messages go in by themselves.')],
} satisfies Record<string, readonly [() => string, () => string]>

export interface WaitingMessage {
  id: string
  from_agent: string
  to_agent: string
  sent_at: string
  reason: keyof typeof reasons
  age_seconds?: number
  /** Absent from a server that does not name it yet. */
  delivery?: Delivery
}

export function useWaitingMessages() {
  return useQuery({
    queryKey: ['messages', 'waiting'],
    queryFn: ({ signal }) => getJson<{ total: number; messages: WaitingMessage[] }>('/api/messages/waiting', signal),
    refetchInterval: WAITING_POLL_MS,
    retry: false,
  })
}

export function waitingCount(n: number) {
  return tn(n, '{n} waiting', '{n} waiting')
}

export function waitingReason(reason: WaitingMessage['reason']) {
  const [label, action] = reasons[reason] ?? reasons.pending
  return [label(), action()].join(' ')
}

export function waitAge(seconds: number | undefined) {
  if (seconds === undefined || !Number.isFinite(seconds)) return ''
  const minutes = Math.floor(seconds / 60)
  return minutes < 1 ? t('Less than 1 min') : t('{n} min', { n: minutes })
}

export function waitingTitle(messages: WaitingMessage[]) {
  const counts = new Map<WaitingMessage['reason'], number>()
  for (const { reason } of messages) counts.set(reason, (counts.get(reason) ?? 0) + 1)
  const oldestDraft = Math.max(...messages.filter(({ reason }) => reason === 'draft').map(({ age_seconds }) => age_seconds ?? 0))
  return [...counts].map(([reason, count]) => [
    waitingCount(count), waitingReason(reason),
    reason === 'draft' ? waitAge(oldestDraft) : '',
  ].filter(Boolean).join(' · ')).join('\n')
}
