import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Check, ChevronDown, ChevronRight, Edit3, ExternalLink, FileCode2, Layers, X } from 'lucide-react'
import { toast } from 'sonner'

import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { EmptyState, ErrorBanner, LoadingSkeleton } from '../../components/states'
import { t, tc } from '../../i18n/scope/views'
import { SETTINGS_CHANNEL } from '../../lib/settings'
import { useKeyedMutation } from '../../lib/useKeyedMutation'
import { threadKey } from '../handover/contract'
import {
  AGENT_INTERPRETATION_DISCLAIMER,
  PROJECT_MEMORY_QUERY_KEY,
  effectiveFragmentWeight,
  fetchChatLineage,
  fetchChatMemory,
  fetchProjectMemory,
  formatTurnsRange,
  isExpandedWork,
  modeToEnabled,
  parseInheritedSpec,
  parsePrefixedIds,
  parseTurnsInput,
  pairedContextsOf,
  patchChatFragment,
  patchChatLineage,
  setChatMemoryMode,
  setProjectMemoryMode,
  type ChatFragmentView,
  type ChatLineageParent,
  type ChatLineageResponse,
  type ChatMemoryResponse,
  type ChatMemoryStateView,
  type ChatTopicView,
  type ExpandedItemView,
  type FragmentHighlightMessage,
  type FragmentQuoteItem,
  type InheritedSpecErrorCode,
  type MemoryChoiceMode,
  type MemoryDepth,
  type PairedContextView,
} from './chatMarkup'

function broadcastSettingsChange(): void {
  try {
    const channel = new BroadcastChannel(SETTINGS_CHANNEL)
    channel.postMessage(null)
    channel.close()
  } catch { /* BroadcastChannel unavailable */ }
}

function useChatMemoryBroadcastSync(queryClient: ReturnType<typeof useQueryClient>, includeProjects = false): void {
  useEffect(() => {
    let channel: BroadcastChannel | undefined
    const refresh = () => {
      if (includeProjects) {
        void queryClient.invalidateQueries({ queryKey: PROJECT_MEMORY_QUERY_KEY })
      }
      void queryClient.invalidateQueries({ queryKey: ['chat-memory'] })
      void queryClient.invalidateQueries({ queryKey: ['chat-memory-lineage'] })
    }
    try { channel = new BroadcastChannel(SETTINGS_CHANNEL) } catch { /* ignore */ }
    channel?.addEventListener('message', refresh)
    return () => { channel?.removeEventListener('message', refresh); channel?.close() }
  }, [queryClient, includeProjects])
}

export function chatMemoryTooltip(state?: ChatMemoryStateView, error?: unknown): string | undefined {
  if (!state) {
    if (!error) return undefined
    return error instanceof Error && error.message ? error.message : t('Chat memory status unavailable')
  }
  if (state.source === 'chat') {
    return state.enabled ? t('enabled in this chat') : t('disabled in this chat')
  }
  if (state.source === 'project') {
    return t('as in project')
  }
  return t('as in all projects')
}

function inheritedSpecErrorText(code: InheritedSpecErrorCode, token?: string): string {
  if (code === 'empty') return t('Enter a parent chat ID, e.g. chat-id or chat-id:12.')
  if (code === 'invalid_chat') return t('Invalid parent chat ID: {token}', { token: token ?? '' })
  if (code === 'invalid_turn') return t('Invalid turn cutoff in {token} (use positive integer after :)', { token: token ?? '' })
  return t('Conflicting turn cutoffs for {token}', { token: token ?? '' })
}

type LineageMutationVars = {
  key: string
  targetAgentId: string
  targetProject: string
  inheritedFrom: ChatLineageParent[]
  clearDraftOnSuccess: boolean
  seq: number
}

export function ChatMemoryPill({
  agentId,
  project,
  state: propState,
}: {
  agentId: string
  project: string
  state?: ChatMemoryStateView
}) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [lineageDraft, setLineageDraft] = useState('')
  const [lineageLocalError, setLineageLocalError] = useState<string | null>(null)
  const wrapRef = useRef<HTMLSpanElement>(null)
  const targetKey = `${project}:${agentId}`
  const currentTargetRef = useRef(targetKey)
  currentTargetRef.current = targetKey
  const menuEpochRef = useRef(0)
  const lineageSeqByKeyRef = useRef<Record<string, number>>({})

  useEffect(() => {
    menuEpochRef.current += 1
    setOpen(false)
    setLineageDraft('')
    setLineageLocalError(null)
  }, [targetKey])

  const memQuery = useQuery({
    queryKey: ['chat-memory', project, agentId, 'log'],
    queryFn: ({ signal }) => fetchChatMemory(agentId, project, { depth: 'log' }, signal),
    enabled: Boolean(agentId && !propState),
    retry: false,
  })
  const state = propState ?? memQuery.data?.state

  const lineageQuery = useQuery<ChatLineageResponse>({
    queryKey: ['chat-memory-lineage', project, agentId],
    queryFn: ({ signal }) => fetchChatLineage(agentId, project, signal),
    enabled: open && Boolean(agentId && project),
    retry: false,
  })

  useChatMemoryBroadcastSync(queryClient)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        menuEpochRef.current += 1
        setOpen(false)
      }
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        menuEpochRef.current += 1
        setOpen(false)
      }
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [open])

  const mutation = useKeyedMutation({
    sharedScope: 'chat-memory',
    keyOf: (vars: { mode: MemoryChoiceMode; targetAgentId: string; targetProject: string; epoch: number }) =>
      `${vars.targetProject}:${vars.targetAgentId}`,
    mutationFn: (vars: { mode: MemoryChoiceMode; targetAgentId: string; targetProject: string; epoch: number }) =>
      setChatMemoryMode(vars.targetAgentId, modeToEnabled(vars.mode), vars.targetProject),
    onSuccess: (res, vars) => {
      queryClient.setQueryData<ChatMemoryResponse>(['chat-memory', vars.targetProject, vars.targetAgentId, 'log'], (old) =>
        old ? { ...old, state: res.state } : old,
      )
      void queryClient.invalidateQueries({ queryKey: ['chat-memory'] })
      broadcastSettingsChange()
      if (
        currentTargetRef.current === `${vars.targetProject}:${vars.targetAgentId}`
        && menuEpochRef.current === vars.epoch
      ) {
        setOpen(false)
      }
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const lineageMutation = useKeyedMutation({
    sharedScope: 'chat-memory-lineage',
    keyOf: (vars: LineageMutationVars) => vars.key,
    mutationFn: (vars: LineageMutationVars) =>
      patchChatLineage(vars.targetAgentId, vars.targetProject, vars.inheritedFrom),
    onSuccess: (res, vars) => {
      if ((lineageSeqByKeyRef.current[vars.key] ?? 0) !== vars.seq) return
      void queryClient.cancelQueries({ queryKey: ['chat-memory-lineage', vars.targetProject, vars.targetAgentId] })
      queryClient.setQueryData<ChatLineageResponse>(
        ['chat-memory-lineage', vars.targetProject, vars.targetAgentId],
        res,
      )
      void queryClient.invalidateQueries({ queryKey: ['chat-memory', vars.targetProject, vars.targetAgentId] })
      broadcastSettingsChange()
      if (currentTargetRef.current === vars.key) {
        setLineageLocalError(null)
        if (vars.clearDraftOnSuccess) setLineageDraft('')
      }
    },
  })

  const pendingHere = mutation.isPendingFor(targetKey)
  const lineagePendingHere = lineageMutation.isPendingFor(targetKey)
  const lineageReady = Boolean(lineageQuery.data)
  const inheritedParents = lineageQuery.data?.lineage.inherited_from ?? []
  const effectiveCutoffs = lineageQuery.data?.effective_cutoffs ?? {}
  const lineageMutationErr = lineageMutation.errorFor(targetKey)
  const lineageError = lineageLocalError ?? (lineageMutationErr ? lineageMutationErr.message : null)

  const submitLineageUpdate = (nextParents: ChatLineageParent[], clearDraftOnSuccess: boolean) => {
    if (!agentId || !project || !lineageReady || lineageMutation.isPendingFor(targetKey)) return
    setLineageLocalError(null)
    lineageMutation.clearError(targetKey)
    const seq = (lineageSeqByKeyRef.current[targetKey] ?? 0) + 1
    lineageSeqByKeyRef.current[targetKey] = seq
    lineageMutation.mutate({
      key: targetKey,
      targetAgentId: agentId,
      targetProject: project,
      inheritedFrom: nextParents,
      clearDraftOnSuccess,
      seq,
    })
  }

  const handleAddLineage = (e: React.FormEvent) => {
    e.preventDefault()
    if (!lineageReady || lineagePendingHere) return
    const parsed = parseInheritedSpec(lineageDraft)
    if (parsed.error) {
      lineageMutation.clearError(targetKey)
      setLineageLocalError(inheritedSpecErrorText(parsed.error, parsed.invalidToken))
      return
    }
    const merged: ChatLineageParent[] = inheritedParents.map((p) =>
      typeof p.up_to_turn === 'number' ? { chat: p.chat, up_to_turn: p.up_to_turn } : { chat: p.chat },
    )
    for (const item of parsed.parents) {
      const idx = merged.findIndex((p) => p.chat === item.chat)
      if (idx >= 0) merged[idx] = item
      else merged.push(item)
    }
    submitLineageUpdate(merged, true)
  }

  const hasError = !state && !propState && memQuery.isError
  const known = Boolean(state)
  const enabled = state?.enabled ?? false
  const currentMode: MemoryChoiceMode | null = state ? state.chat_mode : null
  const tooltip = chatMemoryTooltip(state, hasError ? memQuery.error : undefined)
  const label = state
    ? (state.enabled ? t('Memory: on') : t('Memory: off'))
    : (hasError ? t('Memory: unavailable') : t('Chat memory'))
  const statusAttr = state ? (state.enabled ? '1' : '0') : (hasError ? 'error' : 'unknown')

  return (
    <span ref={wrapRef} className="relative inline-flex items-center shrink-0">
      <button
        type="button"
        onClick={() => {
          menuEpochRef.current += 1
          setOpen((v) => !v)
        }}
        disabled={pendingHere}
        title={tooltip}
        aria-haspopup="menu"
        aria-expanded={open}
        data-chat-memory-pill={agentId}
        data-memory-enabled={statusAttr}
        className={`inline-flex items-center gap-4 px-8 h-20 rounded-pill border text-10 font-mono transition-colors ${
          hasError
            ? 'border-status-amber/60 bg-surface text-status-amber hover:border-status-amber'
            : known && enabled
              ? 'border-brand/50 bg-brand-glow text-primary hover:border-brand'
              : 'border-border-subtle bg-surface text-tertiary hover:text-primary hover:border-brand'
        }`}
      >
        <span
          aria-hidden
          className={`inline-block w-5 h-5 rounded-pill ${
            hasError ? 'bg-status-amber' : known && enabled ? 'bg-brand' : 'bg-tertiary/50'
          }`}
        />
        <span>{label}</span>
      </button>
      {open && (
        <div
          role="menu"
          aria-label={t('Chat memory')}
          data-chat-memory-menu={agentId}
          className="absolute right-0 top-[24px] z-30 min-w-[236px] rounded-input border border-border-default bg-base p-4 shadow-lg flex flex-col gap-1 text-11 font-sans"
        >
          {hasError && tooltip && (
            <div className="px-8 py-4 text-10 text-status-amber border-b border-border-subtle mb-2" role="alert">
              {tooltip}
            </div>
          )}
          {([
            ['inherit', t('As in project')],
            ['on', tc('memory', 'On')],
            ['off', tc('memory', 'Off')],
          ] as const).map(([mode, text]) => {
            const active = currentMode === mode
            return (
              <button
                key={mode}
                type="button"
                role="menuitemradio"
                aria-checked={active}
                data-memory-choice={mode}
                disabled={pendingHere}
                onClick={() => {
                  if (mutation.isPendingFor(targetKey)) return
                  mutation.mutate({
                    mode,
                    targetAgentId: agentId,
                    targetProject: project,
                    epoch: menuEpochRef.current,
                  })
                }}
                className={`w-full flex items-center justify-between gap-8 px-8 py-4 rounded-input text-left ${
                  active ? 'bg-brand-glow text-primary font-medium' : 'text-secondary hover:bg-hover hover:text-primary'
                }`}
              >
                <span>{text}</span>
                {active && <Check size={11} className="text-brand shrink-0" aria-hidden />}
              </button>
            )
          })}

          {Boolean(agentId && project) && (
            <div
              className="mt-2 pt-6 px-6 pb-4 border-t border-border-subtle flex flex-col gap-4"
              data-chat-lineage-section={agentId}
            >
              <div className="flex items-center justify-between gap-4">
                <span className="text-10 font-mono uppercase tracking-wide text-tertiary">{t('Inherited from')}</span>
                {inheritedParents.length > 0 && (
                  <button
                    type="button"
                    disabled={lineagePendingHere}
                    onClick={() => submitLineageUpdate([], false)}
                    data-lineage-clear
                    className="text-10 font-mono text-tertiary hover:text-status-red disabled:opacity-50"
                  >
                    {t('Clear')}
                  </button>
                )}
              </div>

              {lineageQuery.isLoading && !lineageQuery.data ? (
                <span className="text-10 text-tertiary">{t('Loading…')}</span>
              ) : lineageQuery.isError && !lineageQuery.data ? (
                <span className="text-10 text-status-amber" data-lineage-load-error>
                  {lineageQuery.error instanceof Error && lineageQuery.error.message
                    ? lineageQuery.error.message
                    : t('Could not load chat lineage')}
                </span>
              ) : inheritedParents.length === 0 ? (
                <span className="text-10 text-tertiary italic" data-lineage-empty>{t('No inherited chats')}</span>
              ) : (
                <ul className="m-0 p-0 list-none flex flex-col gap-2" data-lineage-list>
                  {inheritedParents.map((parent) => {
                    const cutoff = typeof parent.up_to_turn === 'number'
                      ? parent.up_to_turn
                      : effectiveCutoffs[parent.chat]
                    return (
                      <li
                        key={parent.chat}
                        data-lineage-parent={parent.chat}
                        className="flex items-center justify-between gap-4 px-6 py-2 rounded-input border border-border-subtle bg-surface text-10 font-mono text-primary"
                      >
                        <span className="truncate">
                          {parent.chat}
                          {typeof cutoff === 'number' && <span className="text-tertiary">:{cutoff}</span>}
                        </span>
                        <button
                          type="button"
                          disabled={lineagePendingHere}
                          onClick={() => submitLineageUpdate(inheritedParents.filter((p) => p.chat !== parent.chat), false)}
                          aria-label={t('Remove {chat}', { chat: parent.chat })}
                          data-lineage-remove={parent.chat}
                          className="text-tertiary hover:text-status-red disabled:opacity-50 shrink-0"
                        >
                          <X size={10} aria-hidden />
                        </button>
                      </li>
                    )
                  })}
                </ul>
              )}

              <form onSubmit={handleAddLineage} className="flex items-center gap-4">
                <input
                  type="text"
                  value={lineageDraft}
                  onChange={(e) => {
                    setLineageDraft(e.currentTarget.value)
                    if (lineageLocalError) setLineageLocalError(null)
                    if (lineageMutationErr) lineageMutation.clearError(targetKey)
                  }}
                  placeholder={t('Parent chat ID or chat:turn')}
                  aria-label={t('Inherited from')}
                  disabled={!lineageReady || lineagePendingHere}
                  data-lineage-input
                  className="min-w-0 flex-1 rounded-input border border-border-subtle bg-surface px-6 py-2 text-10 font-mono text-primary"
                />
                <button
                  type="submit"
                  disabled={!lineageReady || lineagePendingHere}
                  data-lineage-add
                  className="px-6 py-2 rounded-input border border-border-subtle bg-elevated text-10 font-mono text-primary hover:border-brand disabled:opacity-50 shrink-0"
                >
                  {t('Add')}
                </button>
              </form>

              {lineageError && (
                <p className="m-0 text-10 text-status-red" role="alert" data-lineage-error>
                  {lineageError}
                </p>
              )}
            </div>
          )}
        </div>
      )}
    </span>
  )
}

export function ChatMemoryModeControl({
  agentId,
  project,
}: {
  agentId: string
  project: string
}) {
  const queryClient = useQueryClient()
  const memQuery = useQuery({
    queryKey: ['chat-memory', project, agentId, 'log'],
    queryFn: ({ signal }) => fetchChatMemory(agentId, project, { depth: 'log' }, signal),
    enabled: Boolean(agentId),
    retry: false,
  })
  const state = memQuery.data?.state

  useChatMemoryBroadcastSync(queryClient)

  const mutation = useKeyedMutation({
    sharedScope: 'chat-memory',
    keyOf: (vars: { mode: string; targetAgentId: string; targetProject: string }) =>
      `${vars.targetProject}:${vars.targetAgentId}`,
    mutationFn: (vars: { mode: string; targetAgentId: string; targetProject: string }) =>
      setChatMemoryMode(vars.targetAgentId, modeToEnabled(vars.mode), vars.targetProject),
    onSuccess: (res, vars) => {
      queryClient.setQueryData<ChatMemoryResponse>(['chat-memory', vars.targetProject, vars.targetAgentId, 'log'], (old) =>
        old ? { ...old, state: res.state } : old,
      )
      void queryClient.invalidateQueries({ queryKey: ['chat-memory'] })
      broadcastSettingsChange()
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const targetKey = `${project}:${agentId}`
  const pendingHere = mutation.isPendingFor(targetKey)

  return (
    <PillGroup
      label={t('Chat memory')}
      value={state ? state.chat_mode : ''}
      clearable={false}
      disabled={pendingHere}
      hint={chatMemoryTooltip(state, memQuery.isError ? memQuery.error : undefined)}
      onChange={(next) => {
        if (mutation.isPendingFor(targetKey)) return
        mutation.mutate({ mode: next, targetAgentId: agentId, targetProject: project })
      }}
      options={[
        ['inherit', t('As in project')],
        ['on', tc('memory', 'On')],
        ['off', tc('memory', 'Off')],
      ]}
    />
  )
}

export function ProjectMemorySwitch({ project }: { project: string }) {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: [...PROJECT_MEMORY_QUERY_KEY, project],
    queryFn: ({ signal }) => fetchProjectMemory(project, signal),
    enabled: Boolean(project),
    retry: false,
  })

  useChatMemoryBroadcastSync(queryClient, true)

  const mutation = useKeyedMutation({
    sharedScope: 'project-memory',
    keyOf: (vars: { mode: string; targetProject: string }) => vars.targetProject,
    mutationFn: (vars: { mode: string; targetProject: string }) =>
      setProjectMemoryMode(vars.targetProject, modeToEnabled(vars.mode)),
    onSuccess: (updated, vars) => {
      queryClient.setQueryData([...PROJECT_MEMORY_QUERY_KEY, vars.targetProject], updated)
      void queryClient.invalidateQueries({ queryKey: PROJECT_MEMORY_QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: ['chat-memory'] })
      broadcastSettingsChange()
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const row = query.data
  const mode = row ? row.mode : ''
  const hint = row
    ? (row.source === 'project'
        ? (row.enabled ? t('Memory: on') : t('Memory: off'))
        : `${row.enabled ? t('Memory: on') : t('Memory: off')} (${t('as in all projects')})`)
    : (query.isError ? chatMemoryTooltip(undefined, query.error) : undefined)

  const pendingHere = mutation.isPendingFor(project)

  return (
    <div data-project-memory-switch={project}>
      <PillGroup
        label={t('Chat memory')}
        value={mode}
        clearable={false}
        disabled={pendingHere}
        hint={hint}
        onChange={(next) => {
          if (mutation.isPendingFor(project)) return
          mutation.mutate({ mode: next, targetProject: project })
        }}
        options={[
          ['inherit', t('As for all')],
          ['on', tc('memory', 'On')],
          ['off', tc('memory', 'Off')],
        ]}
      />
    </div>
  )
}

type MemoryFilter = 'all' | 'important' | 'unmarked'

const DEPTH_OPTIONS: ReadonlyArray<{ id: MemoryDepth; label: () => string }> = [
  { id: 'log', label: () => t('Log') },
  { id: 'quotes', label: () => t('Key quotes') },
  { id: 'highlights', label: () => t('Highlights') },
]

const WEIGHT_OVERRIDE_LEVELS: ReadonlyArray<string> = ['0', '1', '2', '3', '4', '5', '6']

function isImportantFragment(f: ChatFragmentView): boolean {
  if (typeof f.weight_override === 'number') {
    return f.weight_override >= 3 || f.operator_tags.length > 0
  }
  const active = effectiveFragmentWeight(f).weight
  return active >= 3 || f.importance >= 3 || f.operator_tags.length > 0
}

function sideLabel(side: 'u' | 'a' | 'm', author?: string): string {
  if (author) return author
  if (side === 'u') return t('User')
  if (side === 'a') return t('Agent')
  return t('Message')
}

function PairedContextBox({
  ctx,
  expanded,
  loadingAddr,
  onExpand,
}: {
  ctx: PairedContextView
  expanded?: ExpandedItemView
  loadingAddr: string | null
  onExpand: (addr: string) => void
}) {
  const arrow = ctx.direction === '<' ? '←' : '→'
  const fullText = expanded && !isExpandedWork(expanded) ? expanded.text : null
  return (
    <div className="mt-4 ml-8 pl-8 border-l-2 border-border-subtle text-11 text-secondary flex flex-col gap-2" data-paired-context={ctx.addr}>
      <div className="flex items-center gap-6 font-mono text-10 text-tertiary">
        <span>{arrow} {ctx.addr}</span>
        {ctx.total_tokens != null && <span>{ctx.total_tokens} tok</span>}
        {!fullText && (
          <button
            type="button"
            disabled={loadingAddr === ctx.addr}
            onClick={() => onExpand(ctx.addr)}
            className="text-brand hover:underline disabled:opacity-50"
          >
            {loadingAddr === ctx.addr ? t('Loading…') : t('Full')}
          </button>
        )}
      </div>
      {fullText ? (
        <pre className="m-0 whitespace-pre-wrap font-sans text-12 text-primary bg-base/60 rounded-input p-6">{fullText}</pre>
      ) : (
        <>
          {ctx.quotes.map((q, i) => (
            <blockquote key={i} className="m-0 text-12 text-secondary border-l border-border-default pl-6">{q}</blockquote>
          ))}
          {ctx.question_tail && (
            <blockquote className="m-0 text-12 text-primary italic border-l border-brand/50 pl-6">{ctx.question_tail}</blockquote>
          )}
        </>
      )}
    </div>
  )
}

function QuoteRow({
  item,
  expandedMap,
  loadingAddr,
  onExpand,
  onJumpToTurn,
}: {
  item: FragmentQuoteItem
  expandedMap: Record<string, ExpandedItemView>
  loadingAddr: string | null
  onExpand: (addr: string) => void
  onJumpToTurn?: (turn: number) => void
}) {
  const exp = expandedMap[item.addr]
  const fullText = exp && !isExpandedWork(exp) ? exp.text : null
  return (
    <div className="rounded-input border border-border-subtle bg-base/50 px-8 py-6 flex flex-col gap-3" data-quote-addr={item.addr}>
      <div className="flex items-center gap-6 flex-wrap text-10 font-mono text-tertiary">
        <span className={item.side === 'u' ? 'text-primary font-medium' : 'text-brand'}>{sideLabel(item.side, item.author)}</span>
        <span>{item.addr}</span>
        <span>★{item.weight}</span>
        {onJumpToTurn && (
          <button type="button" onClick={() => onJumpToTurn(item.turn)} className="hover:text-brand">
            #{item.turn}
          </button>
        )}
        <button
          type="button"
          disabled={loadingAddr === item.addr}
          onClick={() => onExpand(item.addr)}
          className="ml-auto text-brand hover:underline disabled:opacity-50"
        >
          {fullText ? t('Full loaded') : loadingAddr === item.addr ? t('Loading…') : t('Full')}
        </button>
      </div>
      {fullText ? (
        <pre className="m-0 whitespace-pre-wrap font-sans text-12 text-primary">{fullText}</pre>
      ) : (
        item.quotes.map((q, i) => (
          <blockquote key={i} className="m-0 text-12 text-primary border-l-2 border-brand/40 pl-8">{q}</blockquote>
        ))
      )}
      {pairedContextsOf(item).map((ctx) => (
        <PairedContextBox
          key={`${ctx.direction}:${ctx.addr}`}
          ctx={ctx}
          expanded={expandedMap[ctx.addr]}
          loadingAddr={loadingAddr}
          onExpand={onExpand}
        />
      ))}
    </div>
  )
}

function HighlightMessageRow({
  msg,
  expandedMap,
  loadingAddr,
  onExpand,
  onJumpToTurn,
}: {
  msg: FragmentHighlightMessage
  expandedMap: Record<string, ExpandedItemView>
  loadingAddr: string | null
  onExpand: (addr: string) => void
  onJumpToTurn?: (turn: number) => void
}) {
  const exp = expandedMap[msg.addr]
  const expandedText = exp && !isExpandedWork(exp) ? exp.text : null
  const renderedFull = expandedText ?? (msg.full ? msg.full_text : null)
  return (
    <div className="rounded-input border border-border-subtle bg-base/50 px-8 py-6 flex flex-col gap-3" data-highlight-addr={msg.addr}>
      <div className="flex items-center gap-6 flex-wrap text-10 font-mono text-tertiary">
        <span className={msg.side === 'u' ? 'text-primary font-medium' : 'text-brand'}>{sideLabel(msg.side, msg.author)}</span>
        <span>{msg.addr}</span>
        <span>★{msg.weight}</span>
        {(msg.operator_tags ?? []).map((tag) => (
          <span key={tag} className="px-4 py-0.5 rounded-pill bg-brand-glow text-brand">#{tag}</span>
        ))}
        {msg.full ? (
          <span className="px-4 py-0.5 rounded-pill bg-elevated text-secondary" data-full-badge>
            {t('full')} · {msg.total_tokens} tok
          </span>
        ) : (
          <span className="tabular">{msg.shown_tokens} / {msg.total_tokens} tok</span>
        )}
        {onJumpToTurn && (
          <button type="button" onClick={() => onJumpToTurn(msg.turn)} className="hover:text-brand">
            #{msg.turn}
          </button>
        )}
        {!msg.full && !expandedText && (
          <button
            type="button"
            disabled={loadingAddr === msg.addr}
            onClick={() => onExpand(msg.addr)}
            className="ml-auto text-brand hover:underline disabled:opacity-50"
            data-expand-btn={msg.addr}
          >
            {loadingAddr === msg.addr ? t('Loading…') : t('Full')}
          </button>
        )}
      </div>
      {renderedFull ? (
        <pre className="m-0 whitespace-pre-wrap font-sans text-12 text-primary" data-expanded-text={msg.addr}>{renderedFull}</pre>
      ) : (
        msg.quotes.map((q, i) => (
          <blockquote key={i} className="m-0 text-12 text-primary border-l-2 border-brand/40 pl-8">{q}</blockquote>
        ))
      )}
      {pairedContextsOf(msg).map((ctx) => (
        <PairedContextBox
          key={`${ctx.direction}:${ctx.addr}`}
          ctx={ctx}
          expanded={expandedMap[ctx.addr]}
          loadingAddr={loadingAddr}
          onExpand={onExpand}
        />
      ))}
    </div>
  )
}

interface FragmentDepthBodyProps {
  agentId: string
  project: string
  fragment: Pick<ChatFragmentView, 'id' | 'turns' | 'log' | 'quotes' | 'highlights' | 'tokens_est'>
  initialDepth?: MemoryDepth
  revision?: number
  onJumpToTurn?: (turn: number) => void
}

/**
 * Shared depth view (Log / Key quotes / Highlights + per-item Full expand)
 * used both in ChatMemoryPanel and inside TaskWindow's Task Thread.
 *
 * Isolates all internal state strictly per `project + agentId + fragment.id`
 * via a keyed inner component, and refreshes loaded/expanded state when
 * fragment data or `revision` changes (e.g. after PATCH or Task Thread refetch).
 */
export function FragmentDepthBody(props: FragmentDepthBodyProps) {
  return (
    <FragmentDepthBodyInner
      key={`${props.project}:${props.agentId}:${props.fragment.id}`}
      {...props}
    />
  )
}

const EMPTY_EXPANDED: Record<string, ExpandedItemView> = {}

function pairsSignature(item: { paired_context?: PairedContextView | null; paired_contexts?: PairedContextView[] }): string {
  return pairedContextsOf(item)
    .map((p) => `${p.direction}:${p.addr}:${(p.quotes ?? []).join('\u0001')}:${p.question_tail ?? ''}:${p.total_tokens ?? ''}`)
    .join('\u0003')
}

function FragmentDepthBodyInner({
  agentId,
  project,
  fragment,
  initialDepth = 'log',
  revision = 0,
  onJumpToTurn,
}: FragmentDepthBodyProps) {
  const quotesSig = fragment.quotes
    ? fragment.quotes.map((q) => `${q.addr}:${q.weight}:${q.quotes.join('\u0001')}:${pairsSignature(q)}`).join('\u0002')
    : ''
  const highlightsSig = fragment.highlights
    ? `${fragment.highlights.messages.map((m) => `${m.addr}:${m.weight}:${m.full ? 1 : 0}:${(m.operator_tags ?? []).join(',')}:${m.full_text ?? ''}:${m.quotes.join('\u0001')}:${pairsSignature(m)}`).join('\u0002')}|${fragment.highlights.work?.addr ?? ''}:${fragment.highlights.work?.desc ?? ''}:${(fragment.highlights.work?.files ?? []).join(',')}:${fragment.highlights.work?.tokens_est ?? ''}`
    : ''
  const dataSig = `${revision}|${fragment.turns.join(',')}|${fragment.log}|${fragment.tokens_est}|${quotesSig}|${highlightsSig}`

  // Monotonic transition counter: increments synchronously during render on every dataSig transition
  // so A -> B -> A never aliases stale loading/expanded/loaded state from the earlier A visit.
  const epochSigRef = useRef<{ sig: string; epoch: number }>({ sig: dataSig, epoch: 0 })
  if (epochSigRef.current.sig !== dataSig) {
    epochSigRef.current = { sig: dataSig, epoch: epochSigRef.current.epoch + 1 }
  }
  const epoch = epochSigRef.current.epoch
  const epochRef = useRef<number>(epoch)
  epochRef.current = epoch

  const [depth, setDepth] = useState<MemoryDepth>(initialDepth)
  const [loadedState, setLoadedState] = useState<{
    epoch: number
    quotes?: ChatFragmentView['quotes']
    highlights?: ChatFragmentView['highlights']
  }>({
    epoch,
    quotes: fragment.quotes,
    highlights: fragment.highlights,
  })
  const [expandedState, setExpandedState] = useState<{
    epoch: number
    items: Record<string, ExpandedItemView>
  }>({
    epoch,
    items: EMPTY_EXPANDED,
  })
  const [loadingState, setLoadingState] = useState<{
    epoch: number
    depth: boolean
    addr: string | null
    error: string | null
  }>({
    epoch,
    depth: false,
    addr: null,
    error: null,
  })

  const depthCtrlRef = useRef<AbortController | null>(null)
  const expandCtrlRef = useRef<AbortController | null>(null)
  const depthRef = useRef<MemoryDepth>(depth)
  depthRef.current = depth
  const prevEpochRef = useRef<number>(epoch)

  useEffect(() => () => {
    depthCtrlRef.current?.abort()
    expandCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (prevEpochRef.current === epoch) return
    prevEpochRef.current = epoch
    depthCtrlRef.current?.abort()
    expandCtrlRef.current?.abort()

    const curDepth = depthRef.current
    if ((curDepth === 'quotes' && !fragment.quotes) || (curDepth === 'highlights' && !fragment.highlights)) {
      const reqEpoch = epoch
      const ctrl = new AbortController()
      depthCtrlRef.current = ctrl
      setLoadingState({ epoch: reqEpoch, depth: true, addr: null, error: null })
      void fetchChatMemory(agentId, project, { fragment: fragment.id, depth: curDepth }, ctrl.signal)
        .then((resp) => {
          if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
          const found = resp.fragments.find((f) => f.id === fragment.id)
          if (found) {
            setLoadedState((prev) => ({
              epoch: reqEpoch,
              quotes: found.quotes ?? (prev.epoch === reqEpoch ? prev.quotes : undefined),
              highlights: found.highlights ?? (prev.epoch === reqEpoch ? prev.highlights : undefined),
            }))
          }
        })
        .catch((e) => {
          if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
          setLoadingState((prev) => ({
            epoch: reqEpoch,
            depth: false,
            addr: prev.epoch === reqEpoch ? prev.addr : null,
            error: e instanceof Error ? e.message : String(e),
          }))
        })
        .finally(() => {
          if (!ctrl.signal.aborted && epochRef.current === reqEpoch) {
            setLoadingState((prev) => ({
              epoch: reqEpoch,
              depth: false,
              addr: prev.epoch === reqEpoch ? prev.addr : null,
              error: prev.epoch === reqEpoch ? prev.error : null,
            }))
          }
        })
    }
  }, [epoch, agentId, project, fragment.id, fragment.quotes, fragment.highlights])

  const quotes = fragment.quotes ?? (loadedState.epoch === epoch ? loadedState.quotes : undefined)
  const highlights = fragment.highlights ?? (loadedState.epoch === epoch ? loadedState.highlights : undefined)
  const expanded = expandedState.epoch === epoch ? expandedState.items : EMPTY_EXPANDED
  const loadingDepth = loadingState.epoch === epoch ? loadingState.depth : false
  const loadingAddr = loadingState.epoch === epoch ? loadingState.addr : null
  const error = loadingState.epoch === epoch ? loadingState.error : null

  const switchDepth = useCallback(async (next: MemoryDepth) => {
    const reqEpoch = epochRef.current
    setDepth(next)
    setLoadingState((prev) => ({
      epoch: reqEpoch,
      depth: next === 'log' ? false : (prev.epoch === reqEpoch ? prev.depth : false),
      addr: prev.epoch === reqEpoch ? prev.addr : null,
      error: null,
    }))
    if (next === 'log') {
      depthCtrlRef.current?.abort()
      return
    }
    if (next === 'quotes' && quotes) return
    if (next === 'highlights' && highlights) return
    depthCtrlRef.current?.abort()
    const ctrl = new AbortController()
    depthCtrlRef.current = ctrl
    setLoadingState((prev) => ({
      epoch: reqEpoch,
      depth: true,
      addr: prev.epoch === reqEpoch ? prev.addr : null,
      error: null,
    }))
    try {
      const resp = await fetchChatMemory(agentId, project, { fragment: fragment.id, depth: next }, ctrl.signal)
      if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
      const found = resp.fragments.find((f) => f.id === fragment.id)
      if (found) {
        setLoadedState((prev) => (
          epochRef.current !== reqEpoch
            ? prev
            : {
                epoch: reqEpoch,
                quotes: found.quotes ?? (prev.epoch === reqEpoch ? prev.quotes : undefined),
                highlights: found.highlights ?? (prev.epoch === reqEpoch ? prev.highlights : undefined),
              }
        ))
      }
      if (resp.expanded && Object.keys(resp.expanded).length > 0) {
        setExpandedState((prev) => (
          epochRef.current !== reqEpoch
            ? prev
            : {
                epoch: reqEpoch,
                items: { ...(prev.epoch === reqEpoch ? prev.items : {}), ...resp.expanded },
              }
        ))
      }
    } catch (e) {
      if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
      setLoadingState((prev) => ({
        epoch: reqEpoch,
        depth: false,
        addr: prev.epoch === reqEpoch ? prev.addr : null,
        error: e instanceof Error ? e.message : String(e),
      }))
    } finally {
      if (!ctrl.signal.aborted && epochRef.current === reqEpoch) {
        setLoadingState((prev) => ({
          epoch: reqEpoch,
          depth: false,
          addr: prev.epoch === reqEpoch ? prev.addr : null,
          error: prev.epoch === reqEpoch ? prev.error : null,
        }))
      }
    }
  }, [agentId, project, fragment.id, quotes, highlights])

  const expandAddr = useCallback(async (addr: string) => {
    const reqEpoch = epochRef.current
    expandCtrlRef.current?.abort()
    const ctrl = new AbortController()
    expandCtrlRef.current = ctrl
    setLoadingState((prev) => ({
      epoch: reqEpoch,
      depth: prev.epoch === reqEpoch ? prev.depth : false,
      addr,
      error: null,
    }))
    try {
      const resp = await fetchChatMemory(agentId, project, {
        fragment: fragment.id,
        depth: depth === 'log' ? 'highlights' : depth,
        expand: [addr],
      }, ctrl.signal)
      if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
      if (resp.expanded && Object.keys(resp.expanded).length > 0) {
        setExpandedState((prev) => (
          epochRef.current !== reqEpoch
            ? prev
            : {
                epoch: reqEpoch,
                items: { ...(prev.epoch === reqEpoch ? prev.items : {}), ...resp.expanded },
              }
        ))
      }
    } catch (e) {
      if (ctrl.signal.aborted || epochRef.current !== reqEpoch) return
      setLoadingState((prev) => ({
        epoch: reqEpoch,
        depth: prev.epoch === reqEpoch ? prev.depth : false,
        addr: null,
        error: e instanceof Error ? e.message : String(e),
      }))
    } finally {
      if (!ctrl.signal.aborted && epochRef.current === reqEpoch) {
        setLoadingState((prev) => ({
          epoch: reqEpoch,
          depth: prev.epoch === reqEpoch ? prev.depth : false,
          addr: null,
          error: prev.epoch === reqEpoch ? prev.error : null,
        }))
      }
    }
  }, [agentId, project, fragment.id, depth])

  const workSummary = highlights?.work ?? null
  const workExpanded = workSummary ? expanded[workSummary.addr] : undefined
  const unrenderedExpanded = useMemo(() => {
    const entries = Object.values(expanded)
    if (entries.length === 0) return []
    const shown = new Set<string>()
    if (depth === 'quotes' && quotes) {
      for (const q of quotes) {
        shown.add(q.addr)
        for (const ctx of pairedContextsOf(q)) shown.add(ctx.addr)
      }
    } else if (depth === 'highlights' && highlights) {
      for (const m of highlights.messages) {
        shown.add(m.addr)
        for (const ctx of pairedContextsOf(m)) shown.add(ctx.addr)
      }
      if (workSummary) shown.add(workSummary.addr)
    }
    return entries.filter((item) => !shown.has(item.addr))
  }, [expanded, depth, quotes, highlights, workSummary])

  return (
    <div className="flex flex-col gap-6 min-w-0">
      <div className="flex items-center gap-6 flex-wrap">
        <span className="inline-flex items-center rounded-input border border-border-subtle overflow-hidden text-10 font-mono" role="tablist" aria-label={t('Fragment depth')}>
          {DEPTH_OPTIONS.map((opt, idx) => (
            <button
              key={opt.id}
              type="button"
              role="tab"
              aria-selected={depth === opt.id}
              onClick={() => void switchDepth(opt.id)}
              className={`px-6 h-20 ${idx > 0 ? 'border-l border-border-subtle' : ''} ${
                depth === opt.id ? 'bg-brand-glow text-primary' : 'text-tertiary hover:text-primary'
              }`}
            >
              {opt.label()}
            </button>
          ))}
        </span>
        <button
          type="button"
          disabled={loadingAddr === fragment.id}
          onClick={() => void expandAddr(fragment.id)}
          className="text-10 font-mono text-tertiary hover:text-brand disabled:opacity-50"
          data-expand-fragment={fragment.id}
        >
          {loadingAddr === fragment.id ? t('Loading…') : t('Full')} ({fragment.tokens_est} tok)
        </button>
      </div>

      <p className="m-0 text-12 text-primary leading-relaxed" data-fragment-log={fragment.id}>{fragment.log}</p>

      {error && <p className="m-0 text-11 text-status-red" role="alert">{error}</p>}
      {loadingDepth && <p className="m-0 text-11 text-tertiary font-mono" role="status">{t('Loading…')}</p>}

      {depth === 'quotes' && !loadingDepth && (
        <div className="flex flex-col gap-4" data-depth-panel="quotes">
          {!quotes || quotes.length === 0 ? (
            <p className="m-0 text-11 text-tertiary italic">{t('No high-weight quotes marked in this fragment.')}</p>
          ) : (
            quotes.map((item) => (
              <QuoteRow
                key={item.addr}
                item={item}
                expandedMap={expanded}
                loadingAddr={loadingAddr}
                onExpand={(addr) => void expandAddr(addr)}
                onJumpToTurn={onJumpToTurn}
              />
            ))
          )}
        </div>
      )}

      {depth === 'highlights' && !loadingDepth && (
        <div className="flex flex-col gap-6" data-depth-panel="highlights">
          {highlights?.messages && highlights.messages.length > 0 ? (
            highlights.messages.map((msg) => (
              <HighlightMessageRow
                key={msg.addr}
                msg={msg}
                expandedMap={expanded}
                loadingAddr={loadingAddr}
                onExpand={(addr) => void expandAddr(addr)}
                onJumpToTurn={onJumpToTurn}
              />
            ))
          ) : (
            <p className="m-0 text-11 text-tertiary italic">{t('No marked highlights in this fragment yet.')}</p>
          )}

          {workSummary && (
            <div className="rounded-input border border-border-default bg-elevated/40 px-8 py-6 flex flex-col gap-4" data-work-block={workSummary.addr}>
              <div className="flex items-center gap-6 flex-wrap text-10 font-mono text-tertiary">
                <FileCode2 size={11} className="text-brand shrink-0" aria-hidden />
                <span className="text-secondary">{workSummary.addr}</span>
                <span>{workSummary.tokens_est} tok</span>
                {workSummary.files.map((f) => (
                  <span key={f} className="px-4 py-0.5 rounded-input bg-surface border border-border-subtle text-secondary truncate max-w-[220px]" title={f}>
                    {f}
                  </span>
                ))}
                {!isExpandedWork(workExpanded) && (
                  <button
                    type="button"
                    disabled={loadingAddr === workSummary.addr}
                    onClick={() => void expandAddr(workSummary.addr)}
                    className="ml-auto text-brand hover:underline disabled:opacity-50"
                    data-expand-work={workSummary.addr}
                  >
                    {loadingAddr === workSummary.addr ? t('Loading…') : t('Full')}
                  </button>
                )}
              </div>
              <p className="m-0 text-12 text-secondary">{workSummary.desc}</p>
              {isExpandedWork(workExpanded) && (
                <div className="flex flex-col gap-4 pt-4 border-t border-border-subtle" data-work-expanded={workSummary.addr}>
                  <div className="flex items-center gap-6 rounded-input bg-status-amber/10 border border-status-amber/30 px-6 py-4 text-11 text-status-amber" data-work-disclaimer>
                    <AlertTriangle size={12} className="shrink-0" aria-hidden />
                    <span>{workExpanded.disclaimer || AGENT_INTERPRETATION_DISCLAIMER}</span>
                  </div>
                  {workExpanded.where.length > 0 && (
                    <div className="flex flex-col gap-2">
                      <span className="text-10 font-mono uppercase tracking-wide text-tertiary">{t('Where to look')}</span>
                      <ul className="m-0 pl-14 flex flex-col gap-1 text-11 font-mono text-secondary">
                        {workExpanded.where.map((w, i) => <li key={i}>{w}</li>)}
                      </ul>
                    </div>
                  )}
                  {workExpanded.findings.length > 0 && (
                    <div className="flex flex-col gap-2">
                      <span className="text-10 font-mono uppercase tracking-wide text-tertiary">{t('Findings and unchecked')}</span>
                      <ul className="m-0 pl-14 flex flex-col gap-1 text-12 text-primary">
                        {workExpanded.findings.map((f, i) => <li key={i}>{f}</li>)}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {unrenderedExpanded.length > 0 && (
        <div className="flex flex-col gap-4 pt-4 border-t border-border-subtle" data-expanded-inline>
          {unrenderedExpanded.map((item) => (
            isExpandedWork(item) ? (
              <div key={item.addr} className="rounded-input border border-border-default bg-elevated/40 p-8 flex flex-col gap-4" data-work-expanded={item.addr}>
                <div className="flex items-center gap-6 text-11 text-status-amber" data-work-disclaimer>
                  <AlertTriangle size={12} className="shrink-0" aria-hidden />
                  <span>{item.disclaimer || AGENT_INTERPRETATION_DISCLAIMER}</span>
                </div>
                {item.where.length > 0 && (
                  <ul className="m-0 pl-14 text-11 font-mono text-secondary">{item.where.map((w, i) => <li key={i}>{w}</li>)}</ul>
                )}
                {item.findings.length > 0 && (
                  <ul className="m-0 pl-14 text-12 text-primary">{item.findings.map((f, i) => <li key={i}>{f}</li>)}</ul>
                )}
              </div>
            ) : (
              <div key={item.addr} className="rounded-input border border-border-subtle bg-base/60 p-8 flex flex-col gap-2" data-expanded-text={item.addr}>
                <div className="text-10 font-mono text-tertiary">{item.addr} · {item.tokens_est} tok</div>
                <pre className="m-0 whitespace-pre-wrap font-sans text-12 text-primary">{item.text}</pre>
              </div>
            )
          ))}
        </div>
      )}
    </div>
  )
}

function FragmentEditForm({
  agentId,
  project,
  fragment,
  onCancel,
  onStartSave,
  onSettled,
  onSaved,
}: {
  agentId: string
  project: string
  fragment: ChatFragmentView
  onCancel: () => void
  onStartSave: () => number
  onSettled: (tasks: string[]) => void
  onSaved: (updated: ChatFragmentView, saveSeq: number) => void
}) {
  const [weightOverride, setWeightOverride] = useState<string>(
    typeof fragment.weight_override === 'number' ? String(fragment.weight_override) : 'auto',
  )
  const [turnsText, setTurnsText] = useState<string>(formatTurnsRange(fragment.turns))
  const [tasksText, setTasksText] = useState<string>(fragment.tasks.join(', '))
  const [coresText, setCoresText] = useState<string>(fragment.cores.join(', '))
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const weightOptions: Array<readonly [string, string]> = useMemo(
    () => [
      ['auto', t('Auto')],
      ...WEIGHT_OVERRIDE_LEVELS.map((lvl) => [lvl, lvl] as const),
    ],
    [],
  )

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)
    const turns = parseTurnsInput(turnsText)
    if (!turns) {
      setError(t('Turns must be positive numbers or ranges, e.g. 38-40, 42.'))
      return
    }
    const parsedTasks = parsePrefixedIds(tasksText, 'tk_')
    if (parsedTasks.invalid.length > 0) {
      setError(t('Task IDs must start with tk_: {bad}', { bad: parsedTasks.invalid.join(', ') }))
      return
    }
    const parsedCores = parsePrefixedIds(coresText, 'cr_')
    if (parsedCores.invalid.length > 0) {
      setError(t('Core IDs must start with cr_: {bad}', { bad: parsedCores.invalid.join(', ') }))
      return
    }
    const nextWeightOverride = weightOverride === 'auto' ? null : Number(weightOverride)
    const saveSeq = onStartSave()
    const affected = new Set(parsedTasks.ids)
    setSaving(true)
    try {
      const updated = await patchChatFragment(agentId, fragment.id, project, {
        weight_override: nextWeightOverride,
        turns,
        tasks: parsedTasks.ids,
        cores: parsedCores.ids,
      })
      const saved = 'fragment' in updated ? updated.fragment as ChatFragmentView : updated
      for (const tid of saved?.tasks ?? []) affected.add(tid)
      onSaved(updated, saveSeq)
    } catch (err) {
      if (mountedRef.current) {
        setError(err instanceof Error ? err.message : String(err))
      }
    } finally {
      onSettled([...affected])
      if (mountedRef.current) {
        setSaving(false)
      }
    }
  }

  return (
    <form noValidate onSubmit={(e) => void submit(e)} className="rounded-input border border-brand/40 bg-base/70 p-8 flex flex-col gap-6" data-edit-fragment={fragment.id}>
      <PillGroup
        label={t('Weight override')}
        value={weightOverride}
        onChange={(v) => setWeightOverride(v)}
        options={weightOptions}
        clearable={false}
      />
      <div className="grid grid-cols-1 md:grid-cols-3 gap-6 text-11">
        <label className="flex flex-col gap-2">
          <span className="font-mono text-10 text-tertiary">{t('Turns')}</span>
          <input
            type="text"
            value={turnsText}
            onChange={(e) => setTurnsText(e.currentTarget.value)}
            placeholder="38-40, 42"
            className="rounded-input border border-border-subtle bg-surface px-6 py-4 text-12 font-mono text-primary"
          />
        </label>
        <label className="flex flex-col gap-2">
          <span className="font-mono text-10 text-tertiary">{t('Tasks (tk_…)')}</span>
          <input
            type="text"
            value={tasksText}
            onChange={(e) => setTasksText(e.currentTarget.value)}
            placeholder="tk_1234abcd"
            className="rounded-input border border-border-subtle bg-surface px-6 py-4 text-12 font-mono text-primary"
          />
        </label>
        <label className="flex flex-col gap-2">
          <span className="font-mono text-10 text-tertiary">{t('Cores (cr_…)')}</span>
          <input
            type="text"
            value={coresText}
            onChange={(e) => setCoresText(e.currentTarget.value)}
            placeholder="cr_1234abcd"
            className="rounded-input border border-border-subtle bg-surface px-6 py-4 text-12 font-mono text-primary"
          />
        </label>
      </div>
      {error && <p className="m-0 text-11 text-status-red" role="alert">{error}</p>}
      <div className="flex items-center gap-6">
        <Button type="submit" variant="primary" size="sm" disabled={saving}>
          {saving ? t('Saving…') : t('Save')}
        </Button>
        <Button type="button" variant="ghost" size="sm" disabled={saving} onClick={onCancel}>
          {t('Cancel')}
        </Button>
      </div>
    </form>
  )
}

export function ChatMemoryPanel({
  agentId,
  project,
  onOpenTask,
  onJumpToTurn,
}: {
  agentId: string
  project: string
  onOpenTask?: (id: string) => void
  onJumpToTurn: (turn: number) => void
}) {
  const queryClient = useQueryClient()
  const scopeKey = `${project}:${agentId}`
  const scopeKeyRef = useRef(scopeKey)
  scopeKeyRef.current = scopeKey
  const [filter, setFilter] = useState<MemoryFilter>('all')
  const [collapsedTopics, setCollapsedTopics] = useState<Set<string>>(new Set())
  const [editingKey, setEditingKey] = useState<string | null>(null)
  const [fragmentVersions, setFragmentVersions] = useState<Record<string, number>>({})
  const fragSaveSeqRef = useRef<Record<string, number>>({})

  useEffect(() => {
    setEditingKey(null)
  }, [scopeKey])

  const memQuery = useQuery<ChatMemoryResponse>({
    queryKey: ['chat-memory', project, agentId, 'log'],
    queryFn: ({ signal }) => fetchChatMemory(agentId, project, { depth: 'log' }, signal),
    enabled: Boolean(agentId),
    retry: false,
  })

  useChatMemoryBroadcastSync(queryClient)

  const toggleTopic = (topicKey: string) => {
    setCollapsedTopics((prev) => {
      const next = new Set(prev)
      if (next.has(topicKey)) next.delete(topicKey); else next.add(topicKey)
      return next
    })
  }

  const grouped = useMemo(() => {
    const data = memQuery.data
    if (!data) return [] as Array<{ topic: ChatTopicView; fragments: ChatFragmentView[] }>
    const frags = filter === 'important'
      ? data.fragments.filter(isImportantFragment)
      : data.fragments
    const byTopic = new Map<string, ChatFragmentView[]>()
    for (const f of frags) {
      const list = byTopic.get(f.topic) ?? []
      list.push(f)
      byTopic.set(f.topic, list)
    }
    const out: Array<{ topic: ChatTopicView; fragments: ChatFragmentView[] }> = []
    const seen = new Set<string>()
    for (const tp of data.topics) {
      seen.add(tp.id)
      const list = byTopic.get(tp.id) ?? []
      if (filter === 'important' && list.length === 0) continue
      out.push({ topic: tp, fragments: list })
    }
    for (const [tid, list] of byTopic.entries()) {
      if (seen.has(tid)) continue
      out.push({ topic: { id: tid || 'unassigned', created_at: '', tasks: [], cores: [] }, fragments: list })
    }
    return out
  }, [memQuery.data, filter])

  if (memQuery.isLoading && !memQuery.data) {
    return <div className="p-12"><LoadingSkeleton variant="text" count={3} label={t('Loading chat memory')} /></div>
  }
  if (memQuery.isError) {
    return (
      <div className="p-12">
        <ErrorBanner title={t('Could not load chat memory')} onRetry={() => void memQuery.refetch()} hideDismiss />
      </div>
    )
  }

  const data = memQuery.data
  if (!data) return null
  const cov = data.coverage
  const importantCount = data.fragments.filter(isImportantFragment).length
  const uncovCount = new Set([...cov.unfragmented_turns, ...cov.unmarked_turns]).size

  return (
    <div className="flex flex-col gap-10 p-10 overflow-y-auto flex-1 min-h-0" data-chat-memory-panel={agentId}>
      {/* Coverage banner computed by SP */}
      <div
        className={`rounded-input border px-10 py-6 flex items-center gap-8 flex-wrap text-11 font-mono ${
          cov.unfragmented_turns.length > 0
            ? 'border-status-amber/40 bg-status-amber/10 text-primary'
            : 'border-border-subtle bg-base/50 text-secondary'
        }`}
        data-memory-coverage
      >
        <Layers size={12} className="text-brand shrink-0" aria-hidden />
        <span>{t('{n} turns', { n: cov.total_turns })}</span>
        <span>·</span>
        <span>{t('{n} fragments', { n: data.fragments.length })}</span>
        {cov.unfragmented_turns.length > 0 && (
          <button
            type="button"
            onClick={() => onJumpToTurn(cov.unfragmented_turns[0]!)}
            className="text-status-amber hover:underline"
          >
            {t('{n} turns outside fragments', { n: cov.unfragmented_turns.length })}
          </button>
        )}
        {cov.unmarked_turns.length > 0 && (
          <button
            type="button"
            onClick={() => onJumpToTurn(cov.unmarked_turns[0]!)}
            className="text-tertiary hover:text-brand"
          >
            {t('{n} turns without markup', { n: cov.unmarked_turns.length })}
          </button>
        )}
        {cov.skipped_turns.length > 0 && (
          <span className="text-tertiary">{t('{n} skipped', { n: cov.skipped_turns.length })}</span>
        )}
        <span className="ml-auto">
          <ChatMemoryPill agentId={agentId} project={project} state={data.state} />
        </span>
      </div>

      {/* Filter pills: All / Important / Unmarked */}
      <div className="flex items-center gap-6 flex-wrap text-11 font-mono" role="tablist" aria-label={t('Memory filter')}>
        {([
          ['all', t('All'), data.fragments.length],
          ['important', t('Important'), importantCount],
          ['unmarked', t('Unmarked'), uncovCount],
        ] as const).map(([id, label, count]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={filter === id}
            onClick={() => setFilter(id)}
            className={`px-8 h-22 rounded-pill border ${
              filter === id ? 'border-brand bg-brand-glow text-primary' : 'border-border-subtle text-tertiary hover:text-primary'
            }`}
          >
            {label} <span className="tabular opacity-75">{count}</span>
          </button>
        ))}
      </div>

      {filter === 'unmarked' ? (
        <div className="flex flex-col gap-8" data-unmarked-view>
          <div className="flex flex-col gap-4">
            <span className="text-10 font-mono uppercase tracking-wide text-tertiary">{t('Turns outside fragments')}</span>
            {cov.unfragmented_turns.length === 0 ? (
              <p className="m-0 text-12 text-tertiary italic">{t('Every turn belongs to a fragment or is skipped.')}</p>
            ) : (
              <div className="flex items-center gap-4 flex-wrap">
                {cov.unfragmented_turns.map((n) => (
                  <button
                    key={n}
                    type="button"
                    onClick={() => onJumpToTurn(n)}
                    className="px-6 h-20 rounded-input border border-status-amber/40 bg-status-amber/10 text-11 font-mono text-primary hover:border-brand"
                  >
                    #{n}
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="flex flex-col gap-4">
            <span className="text-10 font-mono uppercase tracking-wide text-tertiary">{t('Turns without micro-markup')}</span>
            {cov.unmarked_turns.length === 0 ? (
              <p className="m-0 text-12 text-tertiary italic">{t('All turns have micro-markup.')}</p>
            ) : (
              <div className="flex items-center gap-4 flex-wrap">
                {cov.unmarked_turns.map((n) => (
                  <button
                    key={n}
                    type="button"
                    onClick={() => onJumpToTurn(n)}
                    className="px-6 h-20 rounded-input border border-border-subtle bg-surface text-11 font-mono text-secondary hover:border-brand"
                  >
                    #{n}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : grouped.length === 0 ? (
        <EmptyState compact title={t('No fragments yet')} subtitle={t('Marked chat fragments will appear here grouped by topic.')} />
      ) : (
        <div className="flex flex-col gap-10">
          {grouped.map(({ topic, fragments }) => {
            const topicKey = `${scopeKey}:${topic.id}`
            const collapsed = collapsedTopics.has(topicKey)
            return (
              <section key={topicKey} className="rounded-card border border-border-subtle bg-surface/60 overflow-hidden" data-topic-group={topic.id}>
                <div className="flex items-center gap-6 px-10 py-6 border-b border-border-subtle bg-base/40 flex-wrap text-11 font-mono">
                  <button
                    type="button"
                    onClick={() => toggleTopic(topicKey)}
                    aria-expanded={!collapsed}
                    className="inline-flex items-center gap-4 text-primary hover:text-brand"
                  >
                    {collapsed ? <ChevronRight size={12} aria-hidden /> : <ChevronDown size={12} aria-hidden />}
                    <span>{topic.id}</span>
                  </button>
                  <span className="text-10 text-tertiary">{t('{n} fragments', { n: fragments.length })}</span>
                  {topic.tasks.map((tid) => (
                    <button
                      key={tid}
                      type="button"
                      onClick={() => onOpenTask?.(tid)}
                      className="px-6 h-18 rounded-pill border border-border-subtle bg-elevated text-10 text-brand hover:border-brand"
                    >
                      {tid}
                    </button>
                  ))}
                  {topic.cores.map((cid) => (
                    <span key={cid} className="px-6 h-18 inline-flex items-center rounded-pill border border-border-subtle bg-base text-10 text-secondary">
                      {cid}
                    </span>
                  ))}
                </div>

                {!collapsed && (
                  <ol className="m-0 p-8 list-none flex flex-col gap-8">
                    {fragments.map((frag) => {
                      const fragKey = `${scopeKey}:${frag.id}`
                      const { weight: activeWeight, overridden: hasWeightOverride } = effectiveFragmentWeight(frag)
                      const fragEditSig = `${frag.weight_override ?? 'auto'}|${frag.importance}|${frag.turns.join(',')}|${frag.tasks.join(',')}|${frag.cores.join(',')}`
                      const saveScopeKey = scopeKey
                      const saveProject = project
                      const saveAgentId = agentId
                      return (
                      <li key={fragKey} className="rounded-input border border-border-subtle bg-surface p-8 flex flex-col gap-6" data-fragment-card={frag.id}>
                        <div className="flex items-center gap-6 flex-wrap text-10 font-mono text-tertiary">
                          <span className="text-primary font-medium">{frag.id}</span>
                          <span>turns {formatTurnsRange(frag.turns)}</span>
                          <span
                            className={hasWeightOverride ? 'text-brand font-medium' : 'text-secondary'}
                            title={hasWeightOverride ? t('Manual weight override') : t('Computed weight')}
                            data-fragment-weight={frag.id}
                            data-weight-override={hasWeightOverride ? String(frag.weight_override) : 'auto'}
                          >
                            ★{activeWeight}{hasWeightOverride ? ` (${t('manual')})` : ''}
                          </span>
                          {frag.operator_tags.map((tag) => (
                            <span key={tag} className="px-4 py-0.5 rounded-pill bg-brand-glow text-brand">#{tag}</span>
                          ))}
                          {frag.tasks.map((tid) => (
                            <button
                              key={tid}
                              type="button"
                              onClick={() => onOpenTask?.(tid)}
                              className="px-4 py-0.5 rounded-pill border border-border-subtle bg-elevated text-brand hover:border-brand"
                            >
                              {tid}
                            </button>
                          ))}
                          {frag.cores.map((cid) => (
                            <span key={cid} className="px-4 py-0.5 rounded-pill border border-border-subtle bg-base text-secondary">
                              {cid}
                            </span>
                          ))}
                          <span className="ml-auto inline-flex items-center gap-6">
                            {frag.turns.length > 0 && (
                              <button
                                type="button"
                                onClick={() => onJumpToTurn(frag.turns[0]!)}
                                className="inline-flex items-center gap-2 text-secondary hover:text-brand"
                              >
                                <ExternalLink size={10} aria-hidden /> {t('chat')}
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={() => setEditingKey(editingKey === fragKey ? null : fragKey)}
                              className="inline-flex items-center gap-2 text-secondary hover:text-brand"
                              data-edit-btn={frag.id}
                            >
                              <Edit3 size={10} aria-hidden /> {t('edit')}
                            </button>
                          </span>
                        </div>

                        {editingKey === fragKey && (
                          <FragmentEditForm
                            key={`${fragKey}:${fragEditSig}`}
                            agentId={agentId}
                            project={project}
                            fragment={frag}
                            onCancel={() => setEditingKey(null)}
                            onStartSave={() => {
                              const next = (fragSaveSeqRef.current[fragKey] ?? 0) + 1
                              fragSaveSeqRef.current[fragKey] = next
                              return next
                            }}
                            onSaved={(rawUpdated, saveSeq) => {
                              if (fragSaveSeqRef.current[fragKey] !== saveSeq) {
                                return
                              }
                              if (scopeKeyRef.current === saveScopeKey) {
                                setEditingKey((cur) => (cur === fragKey ? null : cur))
                              }
                              setFragmentVersions((prev) => ({ ...prev, [fragKey]: (prev[fragKey] ?? 0) + 1 }))
                              const maybeWrapped = rawUpdated as ChatFragmentView | { fragment?: ChatFragmentView }
                              const updated = maybeWrapped && 'fragment' in maybeWrapped && maybeWrapped.fragment
                                ? maybeWrapped.fragment
                                : (maybeWrapped as ChatFragmentView)
                              void queryClient.cancelQueries({ queryKey: ['chat-memory', saveProject, saveAgentId] })
                              if (updated && updated.id === frag.id && Array.isArray(updated.turns)) {
                                queryClient.setQueryData<ChatMemoryResponse>(['chat-memory', saveProject, saveAgentId, 'log'], (old) => {
                                  if (!old) return old
                                  return {
                                    ...old,
                                    fragments: old.fragments.map((f) => (f.id === frag.id ? { ...f, ...updated } : f)),
                                  }
                                })
                              }
                            }}
                            onSettled={(savedTasks) => {
                              void queryClient.invalidateQueries({ queryKey: ['chat-memory', saveProject, saveAgentId] })
                              for (const tid of new Set([...topic.tasks, ...frag.tasks, ...savedTasks])) {
                                void queryClient.invalidateQueries({ queryKey: threadKey(tid) })
                              }
                            }}
                          />
                        )}

                        <FragmentDepthBody
                          agentId={agentId}
                          project={project}
                          fragment={frag}
                          revision={fragmentVersions[fragKey] ?? 0}
                          onJumpToTurn={onJumpToTurn}
                        />
                      </li>
                      )
                    })}
                  </ol>
                )}
              </section>
            )
          })}
        </div>
      )}
    </div>
  )
}
