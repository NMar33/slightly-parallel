import { locale, t } from '../../../i18n/scope/aqua'
import { AGENT_TOOLS, type AgentTerminalKind } from '../../../utils/agentLabel'
import type { TerminalAgentKind } from '../../../lib/terminalLimit'

const AGENT_LABELS = Object.fromEntries(
  AGENT_TOOLS.map((spec) => [spec.terminalKind, spec.label]),
) as Record<AgentTerminalKind, string>

export const limitAgents: Record<TerminalAgentKind, string> = {
  ...AGENT_LABELS,
  shell: t('Shell'),
}

export function memoryText(bytes: number | null): string {
  if (bytes == null) return t('Unavailable')
  const n = new Intl.NumberFormat(locale(), { maximumFractionDigits: 1 })
  return bytes >= 1e9
    ? t('{amount} GB', { amount: n.format(bytes / 1e9) })
    : t('{amount} MB', { amount: n.format(bytes / 1e6) })
}

/** A time as the limit panel shows it: epoch seconds or an ISO string; «Unknown» without one. */
export function whenText(date: string | number | null | undefined): string {
  if (date == null || date === '') return t('Unknown')
  const value = new Date(typeof date === 'number' ? date * 1000 : date)
  if (Number.isNaN(value.getTime())) return t('Unknown')
  return new Intl.DateTimeFormat(locale(), { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(value)
}
