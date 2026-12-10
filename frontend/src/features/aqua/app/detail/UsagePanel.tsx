/**
 * The usage panel, opened by the usage square's click: what the Usage page
 * shows of the plan limits. Its block of limits (each tool's windows with
 * the even-pace mark, Codex's background reading) and, under it, its
 * analysis of what used the limit today, then the way to the Usage page.
 *
 * The reads are the Usage page's own: the limits are the query the square
 * already polls (no second request); today's summary, which holds the
 * analysis, polls at the page's cadence and only while the panel is open.
 */

import { useMemo } from 'react'

import { t } from '../../../../i18n/scope/aqua'
import { useNow } from '../../../../lib/clock'
import { openPage } from '../../../terminal/messageMenu/pop'
import { LIMITS_REREAD_DELAY_MS, refreshLimits, useUsage, useUsageLimits } from '../../../usage/data'
import { LimitsAnalysis } from '../../../usage/LimitsAnalysis'
import { LimitsBlock } from '../../../usage/LimitsBlock'

/** The Usage page's clock for the limits' even pace and resets. */
const NOW_EVERY_MS = 30_000

export default function UsagePanel() {
  const live = useUsageLimits()
  const summary = useUsage('', 'today').data
  const nowMs = useNow(NOW_EVERY_MS)
  const now = useMemo(() => new Date(nowMs), [nowMs])
  const limits = live.data?.limits
  const reread = () => refreshLimits().then((r) => { if (r.refreshed) setTimeout(() => void live.refetch(), LIMITS_REREAD_DELAY_MS) })
  return (
    <div className="flex min-w-0 flex-col gap-16" data-usage-panel>
      {limits && <LimitsBlock limits={limits} now={now} codexPoll={live.data?.codex_poll} onRefresh={reread} />}
      {summary?.analysis && <LimitsAnalysis a={summary.analysis} range={t('today')} onLink={openPage} />}
      <button type="button" className="aq-btn line self-start" onClick={() => openPage('/usage')}>{t('Open the Usage page')}</button>
    </div>
  )
}
