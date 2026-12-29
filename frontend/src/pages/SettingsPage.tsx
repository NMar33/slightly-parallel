import { Fragment, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { RotateCcw, SlidersHorizontal, Undo2 } from 'lucide-react'
import { toast } from 'sonner'

import { ConfirmDialog } from '../components/ConfirmDialog'
import { DataRootCard } from '../components/DataRootCard'
import { WithContents } from '../components/WithContents'
import { AppearanceCard } from '../features/settings/AppearanceCard'
import { GitBackupProjects } from '../features/settings/GitBackupProjects'
import { DataBackupPlace, GitBackupPlace } from '../features/settings/StoredIn'
import { PillGroup } from '../components/PillGroup'
import { Segmented } from '../components/Segmented'
import { LABEL } from '../components/ui'
import {
  PROJECT_MEMORY_QUERY_KEY,
  fetchProjectsMemoryOverview,
  modeToEnabled,
  setProjectMemoryMode,
} from '../features/chats/chatMarkup'
import { ProjectTabsCard } from '../features/settings/ProjectTabsCard'
import { SidebarCard } from '../features/settings/SidebarCard'
import { PromptsCard } from '../features/settings/PromptsCard'
import { ProgramsCard } from '../features/settings/ProgramsCard'
import {
  useSettingsAutosave,
  validateSettingInput,
  validateSettingValue,
  type ExpectedUndo,
  type RowSaveStatus,
} from '../features/settings/autosave'
import {
  dangerWarningFor,
  type DangerWarning,
  type SettingValue,
} from '../features/settings/dangerousSettings'
import { ComputerCard } from '../features/setup/Computer'
import { SchemeSetting } from '../features/terminal/SchemePicker'
import { termLog, type LogMode } from '../features/terminal/telemetry'
import { SCHEME_KEY, SCOPE_KEY } from '../features/terminal/useScheme'
import { Button, Input } from '../components/primitives'
import { ErrorBanner, LoadingSkeleton } from '../components/states'
import {
  SETTINGS_CHANNEL,
  SETTINGS_QUERY_KEY,
  fetchSettings,
  type SettingSpec,
} from '../lib/settings'
import { postJson } from '../lib/getJson'
import { useKeyedMutation } from '../lib/useKeyedMutation'
import { PageHeader } from '../components/PageHeader'
import { LanguagePicker } from '../components/LanguagePicker'
import { t, tc } from '../i18n/scope/pages'

/**
 * SettingsPage — every tunable in the system, rendered generically from the
 * server's schema. Adding a setting on the backend makes it appear here
 * with its label, description, bounds, and default; no frontend change.
 *
 * Every change applies at once through the single serialized POST /api/settings
 * writer and can be undone one step at a time. Dangerous changes ask for
 * confirmation via ConfirmDialog before saving.
 */
const SETTING_ROW_GRID = 'grid grid-cols-1 md:grid-cols-[minmax(0,1fr)_220px] gap-x-24 gap-y-8 items-start'
const SETTING_CONTROL_COL = 'min-w-0 w-full flex items-center justify-start md:justify-end gap-8'

interface PendingDanger {
  key: string
  from: SettingValue | null
  to: SettingValue
  warning: DangerWarning
  onFinish?: () => void
  undoExpected?: ExpectedUndo
}

export default function SettingsPage() {
  useEffect(() => {
    document.title = `${t('Settings')} — Slightly Parallel`
  }, [])

  const query = useQuery({
    queryKey: SETTINGS_QUERY_KEY,
    queryFn: ({ signal }) => fetchSettings(signal),
  })

  const dataRoot = query.data ? dataRootValue(query.data.environment) : ''

  const {
    optimistic,
    rowStatus,
    rowErrors,
    undoDepth,
    isBusy,
    reconfirm,
    commit,
    peekUndo,
    undoLast,
    setRowError,
    clearRowError,
    dismissReconfirm,
  } = useSettingsAutosave(dataRoot)

  const [pendingDanger, setPendingDanger] = useState<PendingDanger | null>(null)

  useEffect(() => {
    setPendingDanger(null)
  }, [dataRoot])

  const specs = useMemo(
    () => (query.data ? query.data.groups.flatMap((g) => g.settings) : []),
    [query.data],
  )

  const historyBytes = query.data?.typing_history_bytes ?? 0
  const valueOf = (s: SettingSpec): SettingValue | null =>
    Object.prototype.hasOwnProperty.call(optimistic, s.key) ? optimistic[s.key] : s.value

  const currentValues = useMemo(() => {
    const out: Record<string, SettingValue | null> = {}
    for (const s of specs) {
      out[s.key] = Object.prototype.hasOwnProperty.call(optimistic, s.key) ? optimistic[s.key] : s.value
    }
    return out
  }, [specs, optimistic])

  const requestChange = (
    spec: SettingSpec,
    nextValue: SettingValue,
    onFinish?: () => void,
  ) => {
    const validation = validateSettingValue(spec, nextValue, currentValues)
    if (!validation.ok) {
      setRowError(spec.key, validation.error)
      return
    }
    const normalized = validation.value
    const current = valueOf(spec)
    if (normalized === current) {
      onFinish?.()
      clearRowError(spec.key)
      return
    }
    const warning = dangerWarningFor(spec, current, normalized)
    if (warning) {
      setPendingDanger({ key: spec.key, from: current, to: normalized, warning, onFinish })
      return
    }
    onFinish?.()
    commit(spec.key, normalized, current)
  }

  const handleUndo = () => {
    if (isBusy) return
    const entry = peekUndo()
    if (!entry) return
    const expected: ExpectedUndo = { id: entry.id, from: entry.from, to: entry.to }
    const spec = specs.find((s) => s.key === entry.key)
    if (spec) {
      const validation = validateSettingValue(spec, entry.from, currentValues)
      if (!validation.ok) {
        setRowError(spec.key, validation.error)
        return
      }
      const current = valueOf(spec)
      const warning = dangerWarningFor(spec, current, entry.from)
      if (warning) {
        setPendingDanger({
          key: spec.key,
          from: current,
          to: entry.from,
          warning,
          undoExpected: expected,
        })
        return
      }
    }
    undoLast(expected)
  }

  return (
    <div className="flex flex-col gap-24 min-w-0">
      <PageHeader
        icon={SlidersHorizontal}
        title={t('Settings')}
        tagline={t('Changes apply at once. Dangerous changes ask for confirmation.')}
      />

      {query.isLoading && !query.data && <LoadingSkeleton variant="card" count={2} />}
      {query.isError && (
        <ErrorBanner
          title={t('Could not load settings')}
          onRetry={() => void query.refetch()}
          hideDismiss
        />
      )}

      {query.data && (
        <WithContents
          label={t('On this page')}
          items={[
            { id: 'language', text: t('Language') },
            { id: 'computer', text: t('On this computer') },
            ...query.data.groups.map((g) => ({
              id: groupAnchor(g.name),
              text: t(g.name),
              note: String(g.settings.length),
            })),
            { id: 'appearance', text: t('Appearance') },
            { id: 'sidebar', text: t('Sidebar') },
            { id: 'project-tabs', text: t('Project tabs') },
            { id: 'prompts', text: t('Agent prompts') },
            { id: 'programs', text: t('Programs') },
            { id: 'data-root', text: t('Data folder') },
            { id: 'environment', text: t('Environment') },
          ]}
        >
          <section id="language" className="rounded-card border border-border-subtle bg-surface p-24 scroll-mt-16">
            <div className={`${SETTING_ROW_GRID} md:items-center`} data-setting-row="language">
              <div className="flex flex-col gap-2 min-w-0" data-setting-text>
                <h2 className="text-16 font-semibold text-primary">{t('Language')}</h2>
                <p className="text-12 text-tertiary break-words">{t('The page reloads in the language you pick.')}</p>
              </div>
              <div className={SETTING_CONTROL_COL} data-setting-control>
                <LanguagePicker />
              </div>
            </div>
          </section>
          <div id="computer" className="scroll-mt-16"><ComputerCard /></div>
          {query.data.groups.map((group) => (
            <section
              key={group.name}
              id={groupAnchor(group.name)}
              className="rounded-card border border-border-subtle bg-surface p-24 flex flex-col gap-16 scroll-mt-16"
            >
              <h2 className="text-16 font-semibold text-primary">{t(group.name)}</h2>
              {group.name === 'Storage' && <h3>{t('Messages, work history and trash')}</h3>}
              {group.settings.map((s) => s.key === SCOPE_KEY ? null : s.key === SCHEME_KEY ? (
                // The terminal's colour scheme: a grid of previews that applies at once.
                <SchemeSetting key={s.key} label={t(s.label)} name={s.key} description={t(s.description)} />
              ) : s.key === 'terminal.log' ? (
                <LogModeRow key={s.key} spec={s} value={valueOf(s)} error={rowErrors[s.key]}
                  onInvalid={(msg) => setRowError(s.key, msg)} onClearError={() => clearRowError(s.key)} />
              ) : (
                <Fragment key={s.key}>
                  {s.key === 'storage.limits_high_mb' && <h3>{t('Service records')}</h3>}
                  <SettingRow
                    spec={s}
                    value={valueOf(s)}
                    currentValues={currentValues}
                    status={rowStatus[s.key]}
                    error={rowErrors[s.key]}
                    isConfirming={pendingDanger?.key === s.key || reconfirm?.key === s.key}
                    onCommit={(v, onFinish) => requestChange(s, v, onFinish)}
                    onInvalid={(msg) => setRowError(s.key, msg)}
                    onClearError={() => clearRowError(s.key)}
                  />
                  {/* Under Data backups folder: active folder and which rule chose it. */}
                  {s.key === 'backup.folder' && <DataBackupPlace />}
                  {/* Under Git backup folder: active folder and which rule chose it. */}
                  {s.key === 'mirror.folder' && <GitBackupPlace />}
                  {/* Under the general switch and its interval: each project's own answer, its copy's size and age. */}
                  {s.key === 'mirror.every_minutes' && <GitBackupProjects />}
                  {/* Under the global chat memory switch: per-project overrides (As for all / On / Off). */}
                  {s.key === 'memory.enabled' && <ChatMemoryProjects />}
                  {s.key === 'storage.typing_high_mb' && historyBytes > Number(valueOf(s)) * 1024 ** 2 && (
                    <p className="text-13 text-secondary">
                      {t('Work history exceeds the limit ({size} MiB). Protected minutes are kept.', {
                        size: (historyBytes / 1024 ** 2).toLocaleString(undefined, { maximumFractionDigits: 2 }),
                      })}
                    </p>
                  )}
                </Fragment>
              ))}
            </section>
          ))}

          <div id="appearance" className="scroll-mt-16"><AppearanceCard /></div>

          <div id="sidebar" className="scroll-mt-16"><SidebarCard /></div>

          <div id="project-tabs" className="scroll-mt-16"><ProjectTabsCard /></div>

          <div id="prompts" className="scroll-mt-16"><PromptsCard /></div>

          <div id="programs" className="scroll-mt-16"><ProgramsCard /></div>

          <div id="data-root" className="scroll-mt-16">
            <DataRootCard current={dataRootValue(query.data.environment)} confirmSwitch />
          </div>

          <section id="environment" className="rounded-card border border-border-subtle bg-surface p-24 flex flex-col gap-8 scroll-mt-16">
            <h2 className="text-16 font-semibold text-primary">
              {t('Environment')}{' '}
              <span className="text-11 font-normal text-tertiary">
                {t('read-only · set in .env, restart to apply')}
              </span>
            </h2>
            {query.data.environment
              .filter((e) => e.key !== 'SCAN_DATA_ROOT')
              .map((e) => (
                <div key={e.key} data-env-row={e.key} className="grid grid-cols-1 md:grid-cols-[140px_minmax(0,1fr)_auto] gap-x-12 gap-y-2 text-12 min-w-0 items-baseline">
                  <span className="text-tertiary min-w-0 break-words" data-env-label>{t(e.label)}</span>
                  <span className="font-mono text-secondary truncate min-w-0" title={e.value} data-env-value>
                    {e.value}
                  </span>
                  <code className="text-10 text-tertiary shrink-0 md:justify-self-end break-all" data-env-key>{e.key}</code>
                </div>
              ))}
          </section>

          <div className="flex items-center gap-8 sticky bottom-0 bg-base py-12 border-t border-border-subtle">
            {undoDepth > 0 && (
              <Button
                variant="ghost"
                size="sm"
                disabled={isBusy}
                onClick={handleUndo}
                iconLeft={<Undo2 size={13} aria-hidden />}
              >
                {t('Undo')} ({undoDepth})
              </Button>
            )}
            <span className="ml-auto text-11 font-mono text-tertiary truncate">
              {query.data.file}
            </span>
          </div>
        </WithContents>
      )}

      {pendingDanger && (
        <ConfirmDialog
          title={pendingDanger.warning.title}
          body={pendingDanger.warning.body}
          confirmLabel={pendingDanger.warning.confirmLabel}
          danger
          pending={false}
          onConfirm={() => {
            const { key, from, to, onFinish, undoExpected } = pendingDanger
            setPendingDanger(null)
            if (undoExpected) {
              onFinish?.()
              const applied = undoLast(undoExpected)
              if (!applied) {
                handleUndo()
              }
            } else {
              const liveSpec = specs.find((s) => s.key === key)
              if (!liveSpec) {
                onFinish?.()
                return
              }
              const liveCurrent = valueOf(liveSpec)
              if (liveCurrent !== from) {
                // Underlying value changed while ConfirmDialog was open: re-validate
                // and re-check danger against the live spec/value instead of stale `from`.
                requestChange(liveSpec, to, onFinish)
              } else {
                const validation = validateSettingValue(liveSpec, to, currentValues)
                if (!validation.ok) {
                  onFinish?.()
                  setRowError(liveSpec.key, validation.error)
                  return
                }
                onFinish?.()
                commit(liveSpec.key, validation.value, from)
              }
            }
          }}
          onClose={() => {
            pendingDanger.onFinish?.()
            setPendingDanger(null)
          }}
        />
      )}

      {!pendingDanger && reconfirm && (() => {
        const spec = specs.find((s) => s.key === reconfirm.key)
        return (
          <ConfirmDialog
            title={reconfirm.warning.title}
            body={reconfirm.warning.body}
            confirmLabel={reconfirm.warning.confirmLabel}
            danger
            pending={false}
            onConfirm={() => {
              const { key, from, to } = reconfirm
              dismissReconfirm(key)
              if (!spec) return
              const liveCurrent = valueOf(spec)
              if (liveCurrent !== from) {
                requestChange(spec, to)
              } else {
                const validation = validateSettingValue(spec, to, currentValues)
                if (!validation.ok) {
                  setRowError(spec.key, validation.error)
                  return
                }
                commit(key, validation.value, from)
              }
            }}
            onClose={() => dismissReconfirm(reconfirm.key)}
          />
        )
      })()}
    </div>
  )
}

/** A unit after a number: its own dictionary entry ("unit:tasks"), since the
 *  same English word as a heading takes another Russian form. */
function unitText(unit: string): string {
  const key = `unit:${unit}`
  const text = t(key)
  return text === key ? unit : text
}

/** A group's heading is its anchor: "Agent signals" → "agent-signals". */
function groupAnchor(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
}

/** The terminal and page log: its mode is saved through the log's own route, and this page's log follows at once. */
function LogModeRow({ spec, value, error, onInvalid, onClearError }: {
  spec: SettingSpec
  value: SettingValue | null
  error?: string
  onInvalid: (message: string) => void
  onClearError: () => void
}) {
  const qc = useQueryClient()
  const change = (v: SettingValue) => {
    onClearError()
    void postJson<{ mode: LogMode }>('/api/terminal/log/mode', { mode: v })
      .then((got) => termLog.setMode(got.mode), (e: Error) => onInvalid(e.message))
      .finally(() => void qc.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY }))
  }
  return (
    <SettingRow spec={spec} value={value} currentValues={{}} error={error} isConfirming={false}
      onCommit={change} onInvalid={onInvalid} onClearError={onClearError}
      description={value === 'full'
        ? t('Full: every key, paste, wheel and frame with its time, to find a bug. Uses more memory and disk; goes back to light after 2 hours.')
        : t('Light: counts slow frames, stalls, errors and lost connections in the terminal and on open pages; a small file a day, shown on the Monitor. With Ultra-log on, the same numbers are written there too. Typed and printed text is never kept.')}
      control={(
        <Segmented label={t(spec.label)} shape="pill" height={20} value={value as LogMode} onChange={change}
          options={[['off', t('off')], ['light', tc('log mode', 'light')], ['full', t('full')]] as const} />
      )} />
  )
}

function SettingRow({
  spec,
  value,
  currentValues,
  status,
  error,
  isConfirming,
  onCommit,
  onInvalid,
  onClearError,
  description = t(spec.description),
  control,
}: {
  spec: SettingSpec
  value: SettingValue | null
  currentValues: Record<string, SettingValue | null>
  status?: RowSaveStatus
  error?: string
  isConfirming: boolean
  onCommit: (v: SettingValue, onFinish?: () => void) => void
  onInvalid: (message: string) => void
  onClearError: () => void
  /** Words of the row's own instead of the server's. */
  description?: string
  /** A control of the row's own instead of the one its type gives. */
  control?: ReactNode
}) {
  const [editing, setEditing] = useState<string | null>(null)
  const editingRef = useRef<string | null>(null)
  const cancellingRef = useRef(false)

  const setEditingText = (next: string | null) => {
    editingRef.current = next
    setEditing(next)
  }

  useEffect(() => {
    editingRef.current = null
    setEditing(null)
  }, [value])

  const isUnknown = Boolean(spec.unknown) && value === null
  const isDefault = !isUnknown && value === spec.default
  const displayedText = editing ?? (value === null ? '' : String(value))

  const submitText = (input?: HTMLInputElement | null) => {
    if (isConfirming) return
    if (input?.validity?.badInput) {
      onInvalid(spec.type === 'float' ? t('Enter a number.') : t('Enter a whole number.'))
      return
    }
    const raw = editingRef.current
    if (raw === null) return
    const result = validateSettingInput(spec, raw, currentValues)
    if (!result.ok) {
      onInvalid(result.error)
      return
    }
    if (result.value === value) {
      setEditingText(null)
      onClearError()
      return
    }
    onCommit(result.value, () => setEditingText(null))
  }

  const handleBlur = (input: HTMLInputElement) => {
    if (cancellingRef.current) {
      cancellingRef.current = false
      return
    }
    submitText(input)
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      e.preventDefault()
      submitText(e.currentTarget)
    } else if (e.key === 'Escape') {
      e.preventDefault()
      cancellingRef.current = true
      setEditingText(null)
      onClearError()
      e.currentTarget.blur()
    }
  }

  return (
    <div className={SETTING_ROW_GRID} data-setting-row={spec.key}>
      <div className="min-w-0" data-setting-text>
        <div className="flex flex-wrap items-center gap-x-8 gap-y-2 min-w-0">
          <span className="text-13 font-medium text-primary break-words">{t(spec.label)}</span>
          <code className="text-10 text-tertiary break-all">{spec.key}</code>
          {!isDefault && (
            <button
              type="button"
              className="inline-flex items-center gap-4 text-11 text-brand hover:underline shrink-0"
              onClick={() => {
                setEditingText(null)
                onClearError()
                onCommit(spec.default)
              }}
              title={t('Reset to default ({value})', { value: String(spec.default) })}
            >
              <RotateCcw size={11} aria-hidden /> {t('default: {value}', { value: String(spec.default) })}
            </button>
          )}
          {status === 'saving' && (
            <span role="status" className="text-11 text-tertiary shrink-0">
              {t('Saving…')}
            </span>
          )}
          {status === 'saved' && (
            <span role="status" className="text-11 text-status-green shrink-0">
              {t('Saved')}
            </span>
          )}
        </div>
        <p className="text-12 text-tertiary leading-relaxed mt-2 max-w-reading break-words">
          {description}
        </p>
        {isUnknown && (
          <p role="status" className="text-12 text-status-amber mt-4 break-words">
            {spec.unknown_reason
              ? t('The limit is unknown ({reason}): no archive is removed.', { reason: t(spec.unknown_reason) })
              : t('The limit is unknown: no archive is removed.')}
          </p>
        )}
        {error && (
          <p role="alert" className="text-12 text-status-red mt-4 break-words">
            {error}
          </p>
        )}
      </div>
      <div className={SETTING_CONTROL_COL} data-setting-control>
        {control ?? (spec.type === 'choice' && spec.free ? (
          <>
            <Input
              type="text"
              list={`opts-${spec.key}`}
              value={displayedText}
              invalid={Boolean(error)}
              onChange={(e) => {
                cancellingRef.current = false
                setEditingText(e.currentTarget.value)
                onClearError()
              }}
              onBlur={(e) => handleBlur(e.currentTarget)}
              onKeyDown={handleKeyDown}
              aria-label={t(spec.label)}
              title={t('Pick one, or type a model name')}
              className="font-mono w-full min-w-0"
            />
            <datalist id={`opts-${spec.key}`}>
              {spec.options.map((o) => <option key={o} value={o} />)}
            </datalist>
          </>
        ) : spec.type === 'choice' ? (
          <select
            value={String(value)}
            aria-invalid={Boolean(error) || undefined}
            onChange={(e) => onCommit(e.currentTarget.value)}
            aria-label={t(spec.label)}
            className={`h-32 px-8 rounded-input border ${error ? 'border-status-red' : 'border-border-default'} bg-surface text-13 text-primary font-mono w-full min-w-0 max-w-full`}
          >
            {spec.options.map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </select>
        ) : spec.type === 'text' ? (
          <Input
            type="text"
            value={displayedText}
            invalid={Boolean(error)}
            onChange={(e) => {
              cancellingRef.current = false
              setEditingText(e.currentTarget.value)
              onClearError()
            }}
            onBlur={(e) => handleBlur(e.currentTarget)}
            onKeyDown={handleKeyDown}
            aria-label={t(spec.label)}
            className="font-mono w-full min-w-0"
          />
        ) : spec.type === 'bool' ? (
          <label className="inline-flex items-center gap-8 cursor-pointer text-13 text-secondary shrink-0">
            <input
              type="checkbox"
              checked={Boolean(value)}
              onChange={(e) => onCommit(e.currentTarget.checked)}
              className="accent-[var(--brand)]"
              aria-label={t(spec.label)}
            />
            {value ? t('on') : t('off')}
          </label>
        ) : (
          <>
            <Input
              type="number"
              step={spec.type === 'float' ? 'any' : undefined}
              value={displayedText}
              invalid={Boolean(error)}
              placeholder={isUnknown ? t('unknown') : undefined}
              min={spec.minimum ?? undefined}
              max={spec.maximum ?? undefined}
              onChange={(e) => {
                cancellingRef.current = false
                setEditingText(e.currentTarget.value)
                onClearError()
              }}
              onBlur={(e) => handleBlur(e.currentTarget)}
              onKeyDown={handleKeyDown}
              aria-label={t(spec.label)}
              className="text-right font-mono flex-1 min-w-0"
            />
            {spec.unit && (
              <span className="text-11 text-tertiary shrink-0 min-w-[36px]">{unitText(spec.unit)}</span>
            )}
          </>
        ))}
      </div>
    </div>
  )
}

/* ---------------------------------------------------------------------------
 * Data folder — rendered by the shared DataRootCard (also used on Setup).
 * ------------------------------------------------------------------------- */

function dataRootValue(
  environment: Array<{ key: string; value: string }>,
): string {
  return environment.find((e) => e.key === 'SCAN_DATA_ROOT')?.value ?? ''
}

function ChatMemoryProjects() {
  const client = useQueryClient()
  const query = useQuery({
    queryKey: PROJECT_MEMORY_QUERY_KEY,
    queryFn: ({ signal }) => fetchProjectsMemoryOverview(signal),
  })

  useEffect(() => {
    let channel: BroadcastChannel | undefined
    const again = () => void client.invalidateQueries({ queryKey: PROJECT_MEMORY_QUERY_KEY })
    try { channel = new BroadcastChannel(SETTINGS_CHANNEL) } catch { /* ignore */ }
    channel?.addEventListener('message', again)
    return () => { channel?.removeEventListener('message', again); channel?.close() }
  }, [client])

  const mutation = useKeyedMutation({
    sharedScope: 'project-memory',
    keyOf: ({ project }: { project: string; mode: string }) => project,
    mutationFn: ({ project, mode }: { project: string; mode: string }) =>
      setProjectMemoryMode(project, modeToEnabled(mode)),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: PROJECT_MEMORY_QUERY_KEY })
      void client.invalidateQueries({ queryKey: ['chat-memory'] })
      try {
        const channel = new BroadcastChannel(SETTINGS_CHANNEL)
        channel.postMessage(null)
        channel.close()
      } catch { /* ignore */ }
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const state = query.data
  if (!state || state.projects.length === 0) return null

  return (
    <div className="flex flex-col gap-8 min-w-0 pt-4 pb-6 border-b border-border-subtle" data-chat-memory-projects>
      <div className="flex items-baseline gap-8 flex-wrap">
        <span className={LABEL}>{t('Chat memory by project')}</span>
        <span className="text-11 text-tertiary">
          {state.global_enabled
            ? t('The switch above is on for all; a project can be left out here.')
            : t('The switch above is off for all; a project can be turned on here.')}
        </span>
      </div>
      <ul className="m-0 p-0 list-none flex flex-col gap-6">
        {state.projects.map((row) => {
          const pendingRow = mutation.isPendingFor(row.project)
          return (
            <li
              key={row.project}
              data-memory-project={row.project}
              className="flex items-center justify-between gap-12 flex-wrap min-w-0"
            >
              <span className="min-w-0 truncate text-13 font-mono text-primary" title={row.project}>
                {row.project}
              </span>
              <PillGroup
                label={row.enabled ? t('on') : t('off')}
                value={row.mode}
                clearable={false}
                disabled={pendingRow}
                onChange={(next) => {
                  if (mutation.isPendingFor(row.project)) return
                  mutation.mutate({ project: row.project, mode: next })
                }}
                options={[
                  ['inherit', t('as for all')],
                  ['on', t('on')],
                  ['off', t('off')],
                ]}
              />
            </li>
          )
        })}
      </ul>
    </div>
  )
}
