import { useCallback, useEffect, useSyncExternalStore } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'

import {
  SETTINGS_QUERY_KEY,
  onDataRootSwitch,
  saveSettings,
  type SettingSpec,
  type SettingsPayload,
} from '../../lib/settings'
import { BACKUP_QUERY_KEY, MIRROR_QUERY_KEY } from './StoredIn'
import { PROJECT_MEMORY_QUERY_KEY } from '../chats/chatMarkup'
import { dangerWarningFor, type DangerWarning, type SettingValue } from './dangerousSettings'
import { t } from '../../i18n/scope/pages'

const SAVED_BADGE_MS = 2500
const UNDO_STACK_MAX = 50
const TEXT_MAX_LEN = 200
export const FREE_CHOICE_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$/
const QUIET_HOURS_RE = /^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$/
const FOLDER_PATH_KEYS = new Set(['backup.folder', 'mirror.folder'])

const STRICT_LOW_HIGH_PAIRS: ReadonlyArray<readonly [string, string]> = [
  ['terminal.resource_yellow', 'terminal.resource_red'],
  ['storage.typing_low_mb', 'storage.typing_high_mb'],
  ['storage.limits_low_mb', 'storage.limits_high_mb'],
]

const MIN_MAX_PAIRS: ReadonlyArray<readonly [string, string]> = [
  ['memory.log_min_chars', 'memory.log_max_chars'],
  ['memory.user_pct_min', 'memory.user_pct_max'],
  ['memory.agent_pct_min', 'memory.agent_pct_max'],
  ['memory.msg_pct_min', 'memory.msg_pct_max'],
]

export type RowSaveStatus = 'saving' | 'saved'

export interface UndoEntry {
  id: number
  key: string
  from: SettingValue
  to: SettingValue
}

export interface ExpectedUndo {
  id: number
  from: SettingValue
  to: SettingValue
}

interface QueuedWrite {
  id: number
  key: string
  value: SettingValue
  from: SettingValue | null
  recordUndo: boolean
  undoEntry?: UndoEntry
}

export interface ValidationResult {
  ok: true
  value: SettingValue
}

export interface ValidationFailure {
  ok: false
  error: string
}

export interface ReconfirmRequest {
  key: string
  from: SettingValue | null
  to: SettingValue
  warning: DangerWarning
}

export interface AutosaveSnapshot {
  optimistic: Record<string, SettingValue>
  rowStatus: Record<string, RowSaveStatus>
  rowErrors: Record<string, string>
  undoDepth: number
  isBusy: boolean
  reconfirm: ReconfirmRequest | null
  reconfirmQueue: readonly ReconfirmRequest[]
}

function isAbsoluteFolderPath(path: string): boolean {
  if (path.startsWith('/')) return true
  if (path === '~' || path.startsWith('~/') || path.startsWith('~\\')) return true
  if (/^[A-Za-z]:[/\\]/.test(path)) return true
  if (/^\\\\[^\\]/.test(path)) return true
  return false
}

/** Validate a typed setting value (used for inputs, resets, selects, and undo). */
export function validateSettingValue(
  spec: SettingSpec,
  value: SettingValue,
  currentValues?: Record<string, SettingValue | null>,
): ValidationResult | ValidationFailure {
  if (spec.type === 'bool') {
    return { ok: true, value: Boolean(value) }
  }
  if (spec.type === 'float') {
    if (typeof value !== 'number' || !Number.isFinite(value)) {
      return { ok: false, error: t('Enter a number.') }
    }
    if (spec.minimum !== null && value < spec.minimum) {
      return { ok: false, error: t('Must be at least {min}.', { min: spec.minimum }) }
    }
    if (spec.maximum !== null && value > spec.maximum) {
      return { ok: false, error: t('Must be at most {max}.', { max: spec.maximum }) }
    }
    return { ok: true, value }
  }
  if (spec.type === 'int') {
    if (typeof value !== 'number' || !Number.isSafeInteger(value)) {
      return { ok: false, error: t('Enter a whole number.') }
    }
    if (spec.minimum !== null && value < spec.minimum) {
      return { ok: false, error: t('Must be at least {min}.', { min: spec.minimum }) }
    }
    if (spec.maximum !== null && value > spec.maximum) {
      return { ok: false, error: t('Must be at most {max}.', { max: spec.maximum }) }
    }
    if (currentValues) {
      for (const [lowKey, highKey] of STRICT_LOW_HIGH_PAIRS) {
        if (spec.key === lowKey) {
          const high = currentValues[highKey]
          if (typeof high === 'number' && value >= high) {
            return { ok: false, error: t('Must be below {max}.', { max: high }) }
          }
        } else if (spec.key === highKey) {
          const low = currentValues[lowKey]
          if (typeof low === 'number' && value <= low) {
            return { ok: false, error: t('Must be above {min}.', { min: low }) }
          }
        }
      }
      for (const [minKey, maxKey] of MIN_MAX_PAIRS) {
        if (spec.key === minKey) {
          const high = currentValues[maxKey]
          if (typeof high === 'number' && value > high) {
            return { ok: false, error: t('Must be at most {max}.', { max: high }) }
          }
        } else if (spec.key === maxKey) {
          const low = currentValues[minKey]
          if (typeof low === 'number' && value < low) {
            return { ok: false, error: t('Must be at least {min}.', { min: low }) }
          }
        }
      }
    }
    return { ok: true, value }
  }
  const raw = String(value)
  if (spec.type === 'choice') {
    const trimmed = spec.free ? raw.trim() : raw
    if (spec.options.includes(trimmed)) {
      return { ok: true, value: trimmed }
    }
    if (spec.free) {
      if (FREE_CHOICE_RE.test(trimmed)) {
        return { ok: true, value: trimmed }
      }
      return { ok: false, error: t('Choose a listed option or enter a valid name.') }
    }
    return { ok: false, error: t('Choose one of the listed options.') }
  }
  if (/[\r\n]/.test(raw) || raw.trim().length > TEXT_MAX_LEN) {
    return { ok: false, error: t('Must be one line of text, at most 200 characters.') }
  }
  const trimmed = raw.trim()
  if (FOLDER_PATH_KEYS.has(spec.key) && trimmed !== '') {
    if (trimmed.includes('\0') || !isAbsoluteFolderPath(trimmed)) {
      return {
        ok: false,
        error: t('Enter a full path, or leave empty to use the data folder.'),
      }
    }
  }
  if (spec.key === 'ping.quiet_hours' && trimmed !== '' && !QUIET_HOURS_RE.test(trimmed)) {
    return { ok: false, error: t('Use HH:MM-HH:MM (24-hour), or leave empty.') }
  }
  return { ok: true, value: trimmed }
}

/** Validate a raw text/number/choice input string before confirmation or POST /api/settings. */
export function validateSettingInput(
  spec: SettingSpec,
  raw: string,
  currentValues?: Record<string, SettingValue | null>,
): ValidationResult | ValidationFailure {
  if (spec.type === 'float') {
    const trimmed = raw.trim()
    if (!trimmed || !/^-?(?:\d+\.?\d*|\.\d+)$/.test(trimmed)) {
      return { ok: false, error: t('Enter a number.') }
    }
    const n = Number(trimmed)
    if (!Number.isFinite(n)) {
      return { ok: false, error: t('Enter a number.') }
    }
    return validateSettingValue(spec, n, currentValues)
  }
  if (spec.type === 'int') {
    const trimmed = raw.trim()
    if (!trimmed || !/^-?\d+$/.test(trimmed)) {
      return { ok: false, error: t('Enter a whole number.') }
    }
    const n = Number(trimmed)
    if (!Number.isSafeInteger(n)) {
      return { ok: false, error: t('Enter a whole number.') }
    }
    return validateSettingValue(spec, n, currentValues)
  }
  return validateSettingValue(spec, raw, currentValues)
}

function patchSettingsPayload(
  prev: SettingsPayload | undefined,
  key: string,
  value: SettingValue,
): SettingsPayload | undefined {
  if (!prev) return prev
  return {
    ...prev,
    groups: prev.groups.map((g) => ({
      ...g,
      settings: g.settings.map((s) =>
        s.key === key ? { ...s, value, unknown: false, unknown_reason: undefined } : s,
      ),
    })),
  }
}

/**
 * Shared serialized FIFO auto-save queue + confirmed LIFO Undo stack scoped to
 * a QueryClient (app lifetime).
 *
 * - Survives SettingsPage unmount/remount so navigating away and back never
 *   spawns a second concurrent POST /api/settings writer.
 * - Coalesces only adjacent forward edits of the same key at the tail of the
 *   queue (never skips across an Undo or another key).
 * - Records entries in `undoStack` only after server confirmation, and blocks
 *   Undo while the queue is busy, so Undo always targets confirmed server
 *   transitions in exact chronological order and never mutates under a dialog.
 * - Re-anchors the next queued write's `from` whenever an earlier write is
 *   rejected or normalized by the server.
 * - Uses two-phase data-folder switching (`begin` pauses draining without
 *   erasing undo; `commit` drops old-folder state and bumps epoch on success;
 *   `cancel` preserves undo and resumes draining if the server refuses).
 */
export class SettingsWriteStore {
  private readonly queryClient: QueryClient
  private readonly listeners = new Set<() => void>()
  private readonly savedTimers = new Map<string, ReturnType<typeof setTimeout>>()

  private queue: QueuedWrite[] = []
  private undoStack: UndoEntry[] = []
  private optimistic: Record<string, SettingValue> = {}
  private rowStatus: Record<string, RowSaveStatus> = {}
  private rowErrors: Record<string, string> = {}

  private nextId = 0
  private epoch = 0
  private activeDrainEpoch: number | null = null
  private inFlightAbort: AbortController | null = null
  private switchingDataRoot = false
  private lastDataRoot = ''
  private reconfirmQueue: ReconfirmRequest[] = []

  private snapshot: AutosaveSnapshot = {
    optimistic: this.optimistic,
    rowStatus: this.rowStatus,
    rowErrors: this.rowErrors,
    undoDepth: 0,
    isBusy: false,
    reconfirm: null,
    reconfirmQueue: [],
  }

  constructor(queryClient: QueryClient) {
    this.queryClient = queryClient
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  getSnapshot = (): AutosaveSnapshot => this.snapshot

  isBusy(): boolean {
    return this.activeDrainEpoch !== null || this.queue.length > 0 || this.switchingDataRoot
  }

  private emit(): void {
    const reconfirmQueue = [...this.reconfirmQueue]
    this.snapshot = {
      optimistic: { ...this.optimistic },
      rowStatus: { ...this.rowStatus },
      rowErrors: { ...this.rowErrors },
      undoDepth: this.undoStack.length,
      isBusy: this.isBusy(),
      reconfirm: reconfirmQueue[0] ?? null,
      reconfirmQueue,
    }
    for (const listener of this.listeners) listener()
  }

  private clearSavedTimer(key: string): void {
    const existing = this.savedTimers.get(key)
    if (existing !== undefined) {
      clearTimeout(existing)
      this.savedTimers.delete(key)
    }
  }

  private scheduleClearSaved(key: string, scheduledEpoch: number): void {
    this.clearSavedTimer(key)
    const timer = setTimeout(() => {
      this.savedTimers.delete(key)
      if (this.epoch !== scheduledEpoch) return
      if (this.rowStatus[key] !== 'saved') return
      const next = { ...this.rowStatus }
      delete next[key]
      this.rowStatus = next
      this.emit()
    }, SAVED_BADGE_MS)
    this.savedTimers.set(key, timer)
  }

  private specOf(key: string): SettingSpec | undefined {
    const payload = this.queryClient.getQueryData<SettingsPayload>(SETTINGS_QUERY_KEY)
    if (!payload) return undefined
    for (const group of payload.groups) {
      const found = group.settings.find((s) => s.key === key)
      if (found) return found
    }
    return undefined
  }

  /**
   * Align the next queued write for `key` with the real confirmed server value.
   * If re-anchoring turns a previously-safe queued forward edit into a dangerous
   * transition, pull it out of the queue and require explicit confirmation.
   */
  private reanchorNext(key: string, confirmed: SettingValue | null): void {
    const idx = this.queue.findIndex((q) => q.key === key)
    if (idx < 0) return
    const nextJob = this.queue[idx]
    nextJob.from = confirmed
    if (nextJob.recordUndo) {
      const spec = this.specOf(key)
      const warning = spec ? dangerWarningFor(spec, confirmed, nextJob.value) : null
      if (warning) {
        this.queue.splice(idx, 1)
        const hasLaterForKey = this.queue.slice(idx).some((q) => q.key === key)
        if (!hasLaterForKey) {
          this.reconfirmQueue = [
            ...this.reconfirmQueue.filter((r) => r.key !== key),
            { key, from: confirmed, to: nextJob.value, warning },
          ]
        } else {
          // A newer edit for the same key supersedes this removed job; re-anchor it instead.
          this.reconfirmQueue = this.reconfirmQueue.filter((r) => r.key !== key)
          this.reanchorNext(key, confirmed)
        }
      }
    }
  }

  dismissReconfirm(key?: string): void {
    if (this.reconfirmQueue.length === 0) return
    if (key !== undefined) {
      const next = this.reconfirmQueue.filter((r) => r.key !== key)
      if (next.length === this.reconfirmQueue.length) return
      this.reconfirmQueue = next
    } else {
      this.reconfirmQueue = this.reconfirmQueue.slice(1)
    }
    this.emit()
  }

  syncDataRoot(dataRoot: string): void {
    if (!dataRoot) return
    if (this.lastDataRoot && this.lastDataRoot !== dataRoot) {
      this.resetForDataRootChange()
    }
    this.lastDataRoot = dataRoot
  }

  beginDataRootSwitch(): void {
    this.switchingDataRoot = true
    this.emit()
  }

  cancelDataRootSwitch(): void {
    if (!this.switchingDataRoot) return
    this.switchingDataRoot = false
    this.emit()
    if (this.queue.length > 0) {
      void this.drain()
    }
  }

  resetForDataRootChange(): void {
    this.epoch += 1
    this.switchingDataRoot = false
    this.activeDrainEpoch = null
    this.inFlightAbort?.abort()
    this.inFlightAbort = null
    this.queue = []
    this.undoStack = []
    this.optimistic = {}
    this.rowStatus = {}
    this.rowErrors = {}
    this.reconfirmQueue = []
    for (const timer of this.savedTimers.values()) clearTimeout(timer)
    this.savedTimers.clear()
    this.emit()
  }

  peekUndo(): UndoEntry | null {
    return this.undoStack.length > 0 ? this.undoStack[this.undoStack.length - 1] : null
  }

  commit(
    key: string,
    value: SettingValue,
    from: SettingValue | null,
    options?: { recordUndo?: boolean; undoEntry?: UndoEntry },
  ): void {
    const recordUndo = options?.recordUndo ?? true
    if (this.reconfirmQueue.some((r) => r.key === key)) {
      this.reconfirmQueue = this.reconfirmQueue.filter((r) => r.key !== key)
    }
    this.optimistic = { ...this.optimistic, [key]: value }
    if (key in this.rowErrors) {
      const nextErrors = { ...this.rowErrors }
      delete nextErrors[key]
      this.rowErrors = nextErrors
    }

    // Only coalesce an adjacent forward edit for the same key at the tail of
    // the queue — never search backwards across an Undo or another key.
    const tail = this.queue.length > 0 ? this.queue[this.queue.length - 1] : undefined
    if (recordUndo && tail && tail.recordUndo && tail.key === key) {
      tail.value = value
    } else {
      const id = ++this.nextId
      this.queue.push({ id, key, value, from, recordUndo, undoEntry: options?.undoEntry })
    }
    this.emit()
    if (!this.switchingDataRoot) {
      void this.drain()
    }
  }

  undoLast(expected?: ExpectedUndo): boolean {
    if (this.isBusy() || this.undoStack.length === 0) return false
    const top = this.undoStack[this.undoStack.length - 1]
    if (
      expected &&
      (top.id !== expected.id || top.from !== expected.from || top.to !== expected.to)
    ) {
      return false
    }
    const entry = this.undoStack.pop()!
    this.emit()
    this.commit(entry.key, entry.from, entry.to, { recordUndo: false, undoEntry: entry })
    return true
  }

  setRowError(key: string, message: string): void {
    this.rowErrors = { ...this.rowErrors, [key]: message }
    this.emit()
  }

  clearRowError(key: string): void {
    if (!(key in this.rowErrors)) return
    const next = { ...this.rowErrors }
    delete next[key]
    this.rowErrors = next
    this.emit()
  }

  private async drain(): Promise<void> {
    const myEpoch = this.epoch
    if (this.switchingDataRoot || this.activeDrainEpoch === myEpoch) return
    this.activeDrainEpoch = myEpoch
    try {
      while (this.epoch === myEpoch && !this.switchingDataRoot && this.queue.length > 0) {
        const job = this.queue.shift()!
        const { id, key, value, from, recordUndo, undoEntry } = job
        this.clearSavedTimer(key)
        this.rowStatus = { ...this.rowStatus, [key]: 'saving' }
        this.emit()

        const controller = new AbortController()
        this.inFlightAbort = controller
        try {
          const returned = await saveSettings({ [key]: value }, controller.signal)
          if (this.epoch !== myEpoch) return

          const authoritative =
            returned && Object.prototype.hasOwnProperty.call(returned, key)
              ? returned[key]
              : value
          await this.queryClient.cancelQueries({ queryKey: SETTINGS_QUERY_KEY })
          if (this.epoch !== myEpoch) return

          this.queryClient.setQueryData<SettingsPayload>(SETTINGS_QUERY_KEY, (prev) =>
            patchSettingsPayload(prev, key, authoritative),
          )
          if (key.startsWith('backup.')) {
            void this.queryClient.invalidateQueries({ queryKey: BACKUP_QUERY_KEY })
          }
          if (key.startsWith('mirror.')) {
            void this.queryClient.invalidateQueries({ queryKey: MIRROR_QUERY_KEY })
          }
          if (key.startsWith('memory.')) {
            void this.queryClient.invalidateQueries({ queryKey: PROJECT_MEMORY_QUERY_KEY })
          }

          if (recordUndo && from !== null && from !== authoritative) {
            this.undoStack = [
              ...this.undoStack,
              { id, key, from, to: authoritative },
            ].slice(-UNDO_STACK_MAX)
          }
          if (this.reconfirmQueue.some((r) => r.key === key)) {
            this.reconfirmQueue = this.reconfirmQueue.filter((r) => r.key !== key)
          }
          if (authoritative !== value) {
            this.reanchorNext(key, authoritative)
          }

          const stillQueued = this.queue.some((q) => q.key === key)
          if (!stillQueued) {
            if (key in this.optimistic) {
              const nextOpt = { ...this.optimistic }
              delete nextOpt[key]
              this.optimistic = nextOpt
            }
            this.rowStatus = { ...this.rowStatus, [key]: 'saved' }
            this.scheduleClearSaved(key, myEpoch)
          }
          if (key in this.rowErrors) {
            const nextErr = { ...this.rowErrors }
            delete nextErr[key]
            this.rowErrors = nextErr
          }
          this.emit()
        } catch (err) {
          if (this.epoch !== myEpoch) return

          const message = err instanceof Error ? err.message : t('Could not save setting.')
          if (!recordUndo && undoEntry) {
            // Because drain is strictly single-flight FIFO, nothing queued
            // after this in-flight Undo has settled yet; pushing it back
            // restores its exact original stack position before later edits.
            this.undoStack = [...this.undoStack, undoEntry].slice(-UNDO_STACK_MAX)
          }
          this.reanchorNext(key, from)

          const stillQueued = this.queue.some((q) => q.key === key)
          if (!stillQueued) {
            if (key in this.optimistic) {
              const nextOpt = { ...this.optimistic }
              delete nextOpt[key]
              this.optimistic = nextOpt
            }
            if (key in this.rowStatus) {
              const nextStatus = { ...this.rowStatus }
              delete nextStatus[key]
              this.rowStatus = nextStatus
            }
          }
          this.rowErrors = { ...this.rowErrors, [key]: message }
          this.emit()
        } finally {
          if (this.inFlightAbort === controller) {
            this.inFlightAbort = null
          }
        }
      }
    } finally {
      if (this.activeDrainEpoch === myEpoch) {
        this.activeDrainEpoch = null
        this.inFlightAbort = null
        if (this.epoch === myEpoch && !this.switchingDataRoot && this.queue.length > 0) {
          void this.drain()
        } else {
          this.emit()
        }
      }
    }
  }
}

const STORES = new WeakMap<QueryClient, SettingsWriteStore>()

export function getSettingsWriteStore(queryClient: QueryClient): SettingsWriteStore {
  let store = STORES.get(queryClient)
  if (!store) {
    store = new SettingsWriteStore(queryClient)
    STORES.set(queryClient, store)
  }
  return store
}

onDataRootSwitch((queryClient, phase) => {
  const store = STORES.get(queryClient)
  if (!store) return
  if (phase === 'begin') {
    store.beginDataRootSwitch()
  } else if (phase === 'commit') {
    store.resetForDataRootChange()
  } else {
    store.cancelDataRootSwitch()
  }
})

export function useSettingsAutosave(dataRoot = '') {
  const queryClient = useQueryClient()
  const store = getSettingsWriteStore(queryClient)

  useEffect(() => {
    store.syncDataRoot(dataRoot)
  }, [store, dataRoot])

  const snap = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot)

  const commit = useCallback(
    (key: string, value: SettingValue, from: SettingValue | null, options?: { recordUndo?: boolean }) => {
      store.commit(key, value, from, options)
    },
    [store],
  )

  const peekUndo = useCallback(() => store.peekUndo(), [store])

  const undoLast = useCallback(
    (expected?: ExpectedUndo) => store.undoLast(expected),
    [store],
  )

  const setRowError = useCallback(
    (key: string, message: string) => {
      store.setRowError(key, message)
    },
    [store],
  )

  const clearRowError = useCallback(
    (key: string) => {
      store.clearRowError(key)
    },
    [store],
  )

  const dismissReconfirm = useCallback(
    (key?: string) => {
      store.dismissReconfirm(key)
    },
    [store],
  )

  return {
    optimistic: snap.optimistic,
    rowStatus: snap.rowStatus,
    rowErrors: snap.rowErrors,
    undoDepth: snap.undoDepth,
    isBusy: snap.isBusy,
    reconfirm: snap.reconfirm,
    commit,
    peekUndo,
    undoLast,
    setRowError,
    clearRowError,
    dismissReconfirm,
  }
}
