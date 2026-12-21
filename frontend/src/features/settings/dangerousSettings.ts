import type { SettingSpec } from '../../lib/settings'
import { t } from '../../i18n/scope/pages'

export type SettingValue = number | boolean | string

type DangerRule =
  | { kind: 'folder-change'; reason: string }
  | { kind: 'reduce-limit'; zeroUnlimited?: boolean; reason: string }
  | { kind: 'disable-bool'; reason: string }
  | { kind: 'unsafe-choice'; unsafeValue: string; reason: string }

/**
 * Single registry of settings whose change in a risky direction requires
 * explicit operator confirmation before saving. Keeping every rule in one
 * place makes adjustments straightforward without touching SettingsPage.
 */
export const DANGEROUS_SETTINGS: Record<string, DangerRule> = {
  // Folder switches
  'backup.folder': {
    kind: 'folder-change',
    reason: 'New data backups will be written to the new folder; existing archives in the old folder are not moved.',
  },
  'mirror.folder': {
    kind: 'folder-change',
    reason: 'Git backup mirrors will be created in the new folder; existing mirrors in the old folder are not moved.',
  },

  // Lowering retention or storage limits (may delete or trim older data)
  'backup.horizon_days': {
    kind: 'reduce-limit',
    reason: 'Lowering backup retention can remove older automatic backups on the next backup run.',
  },
  'backup.keep_manual': {
    kind: 'reduce-limit',
    reason: 'Lowering the number of kept manual backups can remove older unpinned manual backups.',
  },
  'storage.message_csv_limit_mb': {
    kind: 'reduce-limit',
    zeroUnlimited: true,
    reason: 'Lowering this limit can prune older archived message CSV files once they exceed the new cap.',
  },
  'storage.message_db_limit_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering the message database limit can archive and prune older read messages sooner.',
  },
  'storage.message_protected_workdays': {
    kind: 'reduce-limit',
    reason: 'Lowering protected working days allows older read messages to be archived or pruned sooner.',
  },
  'storage.typing_months': {
    kind: 'reduce-limit',
    reason: 'Lowering protected work history allows older typing records to be compacted sooner.',
  },
  'storage.typing_high_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering this threshold triggers compaction of older work history sooner.',
  },
  'storage.typing_low_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering the work history target removes more older records during compaction.',
  },
  'storage.agentops_damaged_days': {
    kind: 'reduce-limit',
    reason: 'Lowering retention deletes damaged AgentOps databases sooner.',
  },
  'storage.trash_days': {
    kind: 'reduce-limit',
    reason: 'Lowering trash retention deletes trashed items sooner.',
  },
  'storage.trash_floor_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering the trash size floor lets older trashed items be deleted sooner.',
  },
  'storage.limits_high_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering this threshold trims older plan limit history sooner.',
  },
  'storage.limits_low_mb': {
    kind: 'reduce-limit',
    reason: 'Lowering the plan limit target keeps less history after trimming.',
  },
  'storage.write_request_hours': {
    kind: 'reduce-limit',
    reason: 'Lowering receipt retention discards older write idempotency receipts sooner.',
  },
  'storage.facts_detail_kib': {
    kind: 'reduce-limit',
    reason: 'Lowering the per-chat facts limit trims older detailed turn facts.',
  },
  'storage.insights_days': {
    kind: 'reduce-limit',
    reason: 'Lowering insight retention removes older unpinned Usage insights sooner.',
  },
  'storage.server_log_days': {
    kind: 'reduce-limit',
    zeroUnlimited: true,
    reason: 'Setting or lowering server log retention removes older compressed server log archives.',
  },
  'storage.server_log_max_mb': {
    kind: 'reduce-limit',
    zeroUnlimited: true,
    reason: 'Setting or lowering the server log limit removes older compressed server log archives above the cap.',
  },
  'monitor.keep_raw_hours': {
    kind: 'reduce-limit',
    reason: 'Lowering raw sample retention deletes older system monitor samples sooner.',
  },
  'monitor.keep_minutes_days': {
    kind: 'reduce-limit',
    reason: 'Lowering minute-average retention deletes older system monitor history sooner.',
  },
  'monitor.keep_quarters_days': {
    kind: 'reduce-limit',
    reason: 'Lowering 15-minute average retention deletes older system monitor history sooner.',
  },
  'monitor.keep_events_days': {
    kind: 'reduce-limit',
    reason: 'Lowering event retention deletes older system monitor events sooner.',
  },

  // Turning off backups / protection or weakening security
  'backup.enabled': {
    kind: 'disable-bool',
    reason: 'Turning off automatic backups stops scheduled snapshots of your data folder.',
  },
  'mirror.enabled': {
    kind: 'disable-bool',
    reason: 'Turning off Git backup stops mirroring branches outside your working repositories.',
  },
  'storage.message_csv': {
    kind: 'disable-bool',
    reason: 'Turning off the CSV copy stops maintaining plain-text backups of messages alongside SQLite.',
  },
  'agents.mcp_only': {
    kind: 'disable-bool',
    reason: 'Allowing agents to write outside MCP relaxes the server write-path guard.',
  },
  'terminal.program_clipboard': {
    kind: 'unsafe-choice',
    unsafeValue: 'allow',
    reason: 'Allowing OSC 52 lets programs running in terminals overwrite your system clipboard without asking.',
  },
  'terminal.keep': {
    kind: 'unsafe-choice',
    unsafeValue: 'plain',
    reason: 'Switching to plain terminals stops keeping terminal sessions alive when Slightly Parallel restarts.',
  },
}

export interface DangerWarning {
  title: string
  body: string
  confirmLabel: string
}

/**
 * Returns confirmation copy when moving `spec` from `from` to `to` crosses a
 * dangerous threshold, or `null` when the change is safe to apply immediately.
 */
export function dangerWarningFor(
  spec: SettingSpec,
  from: SettingValue | null,
  to: SettingValue,
): DangerWarning | null {
  const rule = DANGEROUS_SETTINGS[spec.key]
  if (!rule) return null

  let triggered = false
  if (rule.kind === 'folder-change') {
    triggered = String(to).trim() !== String(from ?? '').trim()
  } else if (rule.kind === 'reduce-limit') {
    if (typeof to === 'number') {
      if (from === null) {
        triggered = to > 0
      } else if (typeof from === 'number') {
        if (rule.zeroUnlimited) {
          triggered = (from === 0 && to > 0) || (from > 0 && to > 0 && to < from)
        } else {
          triggered = to < from
        }
      }
    }
  } else if (rule.kind === 'disable-bool') {
    triggered = from === true && to === false
  } else if (rule.kind === 'unsafe-choice') {
    triggered = to === rule.unsafeValue && from !== rule.unsafeValue
  }

  if (!triggered) return null
  return {
    title: t('Confirm setting change'),
    body: `${t(spec.label)} (${String(from ?? t('unknown'))} → ${String(to)}): ${t(rule.reason)}`,
    confirmLabel: t('Apply change'),
  }
}
