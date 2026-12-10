/**
 * The plan limits of each tool, as the Usage page draws them first: per
 * tool (per account, when it reports several) its 5-hour and weekly
 * windows as bars with the even-pace mark, the reset and the reading's
 * time; under Codex's row, how its background reading goes. The terminal
 * window's usage panel draws the same block.
 */

import { Fragment, useState } from 'react'

import { Button } from '../../components/primitives'
import { t, tn } from '../../i18n/scope/system'
import { toolColor, toolName, toolOrder, type CodexPoll, type LimitReading, type LimitWindow, type Limits, type ToolLimits } from './data'
import { pct, pctValue } from './format'
import { clock, evenPace, isPast, windowReset } from './time'

const WINDOWS: Array<readonly ['five_hour' | 'seven_day', string]> = [
  ['five_hour', t('5-hour limit')],
  ['seven_day', t('weekly limit')],
]

/** The window's length when the server did not say it: Claude Code's are fixed; another tool's is not assumed. */
function spanOf(tool: string, key: 'five_hour' | 'seven_day', w: LimitWindow): number | null {
  if (w.span_s && w.span_s > 0) return w.span_s
  if (tool !== 'claude-code') return null
  return key === 'five_hour' ? 5 * 3600 : 7 * 86400
}

/** One block of bars: per tool with limits, its 5-hour and weekly windows. */
export function LimitsBlock({ limits, now = new Date(), codexPoll, onRefresh }: {
  limits: Limits; now?: Date; codexPoll?: CodexPoll; onRefresh?: () => Promise<unknown>
}) {
  const tools = Object.keys(limits).sort((a, b) => toolOrder(a) - toolOrder(b))
  const claude = limits['claude-code']
  return (
    <section aria-label={t('Plan limits')} className="rounded-card border border-border-subtle bg-surface px-16 py-12 flex flex-col gap-10">
      {!claude && (
        <div className="flex flex-col gap-4">
          <ToolLabel tool="claude-code" />
          <p className="text-12 text-secondary">{t('No limits from Claude Code yet. They appear after the first reply in a chat, on Pro and Max plans.')}</p>
        </div>
      )}
      {tools.map((tool) => (
        <Fragment key={tool}>
          <ToolSeries tool={tool} lim={limits[tool]!} now={now} />
          {tool === 'codex' && codexPoll?.found && limits[tool]!.stale && <CodexRead poll={codexPoll} onRefresh={onRefresh} />}
        </Fragment>
      ))}
      {!limits.codex && codexPoll?.found && (
        <div data-testid="limits-codex-empty" className="flex flex-col gap-4">
          <ToolLabel tool="codex" />
          <CodexRead poll={codexPoll} onRefresh={onRefresh} first />
        </div>
      )}
      {tools.length > 0 && (
        <p className="text-11 text-secondary">{t('The mark on a bar is even pace: where the bar would be if the plan were used evenly over the window.')}</p>
      )}
    </section>
  )
}

/**
 * Under Codex's row when it has no fresh reading: how it is read (before the
 * first one), why the last try failed, and the way to ask now. The last good
 * reading stays drawn above it.
 */
function CodexRead({ poll, onRefresh, first = false }: { poll: CodexPoll; onRefresh?: () => Promise<unknown>; first?: boolean }) {
  const [busy, setBusy] = useState(false)
  const ask = () => {
    if (!onRefresh) return
    setBusy(true)
    void onRefresh().finally(() => setBusy(false))
  }
  const how = !first ? '' : poll.enabled
    ? tn(poll.every_hours, 'Codex is on this machine. Its limits are read every {n} hour.', 'Codex is on this machine. Its limits are read every {n} hours.')
    : t('Codex is on this machine. Reading its limits in the background is off in Settings.')
  const text = [how, poll.cause ? t('Could not read them: {cause}.', { cause: poll.cause }) : ''].filter(Boolean).join(' ')
  return (
    <div data-testid="limits-codex-read" className="flex flex-col gap-4">
      {text && <p className="text-12 text-secondary">{text}</p>}
      {onRefresh && (
        <div>
          <Button variant="secondary" size="sm" type="button" disabled={busy} onClick={ask}>{t('Read now')}</Button>
        </div>
      )}
    </div>
  )
}

/** An account's name after the tool's: the first characters of its key. */
export function seriesName(tool: string, account: string): string {
  return `${toolName(tool)} · ${t('account {key}', { key: (account || '—').slice(0, 8) })}`
}

/**
 * A tool's limits: one group of rows, or — when it reports several accounts
 * (the limits are an account's, whatever the model) — one group per
 * account, newest first, each named after its account's key.
 */
function ToolSeries({ tool, lim, now }: { tool: string; lim: ToolLimits; now: Date }) {
  const series = lim.series ?? []
  const accounts = lim.accounts_n ?? new Set(series.map((x) => x.account)).size
  if (series.length <= 1 || accounts <= 1) return <ToolLimitRows tool={tool} lim={lim} now={now} />
  return (
    <div data-testid={`limits-${tool}`} className="flex flex-col gap-10">
      {series.map((one) => (
        <ToolLimitRows key={one.account} tool={tool} lim={one} now={now}
          name={seriesName(tool, one.account)} id={`${tool}-${one.account || 'none'}`} />
      ))}
    </div>
  )
}

function ToolLabel({ tool, aside, name }: { tool: string; aside?: string; name?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-10 flex-wrap">
      <span className="text-10 font-mono uppercase tracking-wider" style={{ color: toolColor(tool) }}>{name ?? toolName(tool)}</span>
      {aside && <span className="text-10 font-mono uppercase tracking-wider text-secondary">{aside}</span>}
    </div>
  )
}

function ToolLimitRows({ tool, lim, now, name, id }: { tool: string; lim: LimitReading; now: Date; name?: string; id?: string }) {
  // The server's words for the reading's time: the weekday when it was another day.
  const time = lim.read_at_text || (lim.read_at ? clock(lim.read_at) : '')
  const read = time
    ? (lim.source === 'statusline' ? t('read {time}, from the open chat', { time })
      : lim.source === 'app-server' ? t('read {time}, from app-server', { time }) : t('read {time}', { time }))
    : ''
  const windows = WINDOWS.filter(([k]) => lim[k])
  return (
    <div data-testid={`limits-${id ?? tool}`} className={`flex flex-col gap-6 ${lim.stale ? 'opacity-60' : ''}`}>
      <ToolLabel tool={tool} aside={read} name={name} />
      {windows.length === 0 ? (
        <p className="text-12 text-secondary">{t('{tool}: no limits in its log. Its log format may have changed.', { tool: toolName(tool) })}</p>
      ) : (
        <div className="grid grid-cols-[96px_minmax(0,1fr)_44px] sm:grid-cols-[96px_minmax(0,2fr)_44px_minmax(0,1fr)] gap-x-14 gap-y-4 sm:gap-y-8 items-center text-12">
          {windows.map(([k, word]) => <LimitRow key={k} word={word} w={lim[k]!} span={spanOf(tool, k, lim[k]!)} now={now} weekly={k === 'seven_day'} />)}
        </div>
      )}
      {lim.stale && time && (
        <p className="text-11 text-secondary">
          {tool === 'claude-code'
            ? t('Claude Code sends its limits only while a chat is open. Last reading {time}.', { time })
            : t('Last reading {time}.', { time })}
        </p>
      )}
    </div>
  )
}

function LimitRow({ word, w, span, now, weekly }: { word: string; w: LimitWindow; span: number | null; now: Date; weekly: boolean }) {
  // A reset that passed with no reading since: the bar is empty, not 0%.
  const gone = !!w.expired || isPast(w.resets_at, now)
  const shown = gone ? null : pctValue(w.used == null ? null : w.used / 100)
  const used = shown == null ? 0 : Math.min(100, shown)
  const fill = used >= 95 ? 'var(--status-red)' : used >= 80 ? 'var(--status-amber)' : 'var(--brand)'
  const pace = gone || span == null ? null : evenPace(w.resets_at, span, now)
  const paceText = pace == null ? '' : t('Even pace: {pct} of the window has passed', { pct: pct(pace) })
  const reset = windowReset(w, now, weekly)
  return (
    <>
      <span className="text-secondary">{word}</span>
      <div className="relative h-10" role="img" aria-label={[`${word} ${shown == null ? '—' : `${shown}%`}`, paceText, reset].filter(Boolean).join(', ')}>
        <div className="absolute inset-0 rounded-bar bg-elevated overflow-hidden">
          <div className="absolute inset-y-0 left-0 rounded-bar" style={{ width: `${used}%`, background: fill }} />
        </div>
        {pace != null && (
          <span className="absolute -top-2 -bottom-2 w-2 rounded-pill" style={{ left: `calc(${pace * 100}% - 1px)`, background: 'var(--text-tertiary)' }}
            title={paceText} />
        )}
      </div>
      <span className="font-mono tabular text-right text-primary">{shown == null ? '—' : `${shown}%`}</span>
      {/* Below sm the reset words take a row of their own and may wrap. */}
      <span className="col-span-3 sm:col-span-1 text-secondary sm:truncate pb-4 sm:pb-0">{reset}</span>
    </>
  )
}
