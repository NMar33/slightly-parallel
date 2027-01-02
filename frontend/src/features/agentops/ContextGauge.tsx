import { useState } from 'react'
import { Snowflake } from 'lucide-react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { ApiError } from '../../lib/getJson'
import { exactTokens, formatTokens } from '../usage/format'
import { useCommand, wayOn } from './commands'
import { gaugeScale } from './contextFacts'
import { Stamp } from './Display'
import { ActionModal, CommandError } from './GraphReview'
import type { ContextFact, ContextPolicy, HubView, Member, ProjectView, TeamView, Zone } from './view'

const COLOR: Record<Zone, string> = { green: 'var(--status-green)', yellow: 'var(--status-amber)', red: 'var(--status-red)' }
const zoneWord = (zone: Zone) => ({ green: t('Within the limits'), yellow: t('Over the first limit'), red: t('Over the second limit') })[zone]
export const limits = (policy?: ContextPolicy) => policy ? `${formatTokens(policy.green)} / ${formatTokens(policy.red)}` : t('Unknown')

/** How full the context of a chat is, with a mark at each limit. Nothing is drawn for a size nobody reported. */
export function ContextGauge({ fact, wide }: { fact?: ContextFact; wide?: boolean }) {
  if (!fact) return null
  const { filled, green, red } = gaugeScale(fact)
  const title = [`${t('Context')} · ${exactTokens(fact.tokens)}`, zoneWord(fact.zone), limits(fact),
    fact.cache_cold && t('The cache is cold: the last turn was over an hour ago')].filter(Boolean).join(' · ')
  return <span className={'inline-flex items-center gap-4 shrink-0 text-11 tabular ' + (wide ? 'w-full' : '')} title={title}>
    <span role="meter" aria-label={t('Context')} aria-valuemin={0} aria-valuenow={fact.tokens} aria-valuemax={Math.max(fact.red, fact.tokens)}
      aria-valuetext={title} className={'relative h-6 rounded-pill bg-elevated ' + (wide ? 'flex-1' : 'w-32')}>
      <span className="absolute inset-y-0 left-0 rounded-pill" style={{ width: filled + '%', background: COLOR[fact.zone] }} />
      {[green, red].map((at, i) => <span key={i} className="absolute -inset-y-2 w-1 bg-[var(--text-secondary)]" style={{ left: at + '%' }} />)}
    </span>
    <span style={{ color: `var(--status-${{ green: 'green', yellow: 'amber', red: 'red' }[fact.zone]}-ink)` }}>{formatTokens(fact.tokens)}</span>
    {fact.cache_cold && <Snowflake size={11} aria-hidden="true" className="text-status-info" />}
  </span>
}

/** The limits are typed in thousands of tokens, the way they are spoken of. */
export function PolicyEditor({ view, team, policy, close }: {
  view: ProjectView; team?: TeamView; policy?: ContextPolicy; close: () => void
}) {
  const command = useCommand(view.project)
  const [green, setGreen] = useState(policy ? String(policy.green / 1000) : '')
  const [red, setRed] = useState(policy ? String(policy.red / 1000) : '')
  const value = { green: Math.round(Number(green) * 1000), red: Math.round(Number(red) * 1000) }
  const valid = value.green > 0 && value.green < value.red
  const access = team ? view.permission(team.id, 'ops_graph') : view.permission('project', 'ops_config')
  const title = t('Context limits')
  return <ActionModal label={title} busy={command.isPending} close={close} heading={<h2>{title} · {team?.name ?? view.project}</h2>}>
    <form noValidate className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (!valid || !access.allowed || command.isPending) return
      command.mutate({ op: 'team_control', body: { op: 'policy', ...(team && { team_id: team.id }),
        context_green: value.green, context_red: value.red } }, { onSuccess: close })
    }}>
      <p>{t('The coordinator gets one message when a chat passes each limit.')}</p>
      <div className="flex flex-wrap gap-12">
        <label className={FIELD_LABEL}>{t('First limit, thousands of tokens')}
          <input className={FIELD} type="number" min={1} step="any" value={green} onChange={e => setGreen(e.target.value)} /></label>
        <label className={FIELD_LABEL}>{t('Second limit, thousands of tokens')}
          <input className={FIELD} type="number" min={1} step="any" value={red} onChange={e => setRed(e.target.value)} /></label>
      </div>
      {!valid && !!green && !!red && <p role="alert">{t('The second limit must be higher than the first.')}</p>}
      {!access.allowed && <p role="alert">{access.reason ?? t('Unavailable')}</p>}
      <CommandError command={command} />
      <Button type="submit" variant="primary" className="self-start" disabled={!valid || !access.allowed || command.isPending}>{t('Save changes')}</Button>
    </form>
  </ActionModal>
}

/** Longer texts and line breaks are refused by the server. */
const FOCUS_MAX_CHARS = 400
/** The CLIs whose compact takes words about what to keep. */
const FOCUSED = ['claude-code']

function CompactForm({ view, team, hub, member, seat, fact, close }: CompactProps & { close: () => void }) {
  const command = useCommand(view.project)
  // A cache that goes cold while the form is open is asked about too, before anything is forced.
  const [warned, warn] = useState(fact.cache_cold)
  const [focus, describe] = useState('')
  const title = t('Compact context')
  return <ActionModal label={title} busy={command.isPending} close={close} heading={<h2>{title} · {member.name} · {team.name}</h2>}>
    <form className="flex flex-col gap-12" onSubmit={event => {
      event.preventDefault()
      if (command.isPending) return
      if (fact.cache_cold && !warned) { warn(true); return }
      // A refused request did nothing. The next one can say something else, so it is a new one.
      if (command.error instanceof ApiError && command.error.status === 409) command.reset()
      command.mutate({ op: 'team_control', body: { op: 'compact', team_id: team.id, slot: hub.name, participation_id: seat,
        ...(focus.trim() && { focus: focus.trim() }), ...(warned && { force: true }) } },
        // The server may know of a cold cache before the page does.
        { onSuccess: close, onError: error => { if (wayOn(error) === 'force') warn(true) } })
    }}>
      <ContextGauge fact={fact} wide />
      <p>{t('The chat is replaced with its summary. Files and the terminal stay.')}</p>
      {warned && <p role="alert">{t('The cache is cold, so compacting reads the whole context again at the full price.')}
        {fact.last_turn_at && <> {t('Last turn')} · <Stamp at={fact.last_turn_at} ago /></>}</p>}
      {FOCUSED.includes(member.cli ?? '') && <label className={FIELD_LABEL}>{t('What to keep (optional)')}
        <input className={FIELD} maxLength={FOCUS_MAX_CHARS} value={focus} onChange={e => describe(e.target.value)} /></label>}
      <CommandError command={command} />
      <Button type="submit" variant="primary" className="self-start" disabled={command.isPending || wayOn(command.error) === 'gone'}>
        {warned ? t('Compact anyway') : title}</Button>
    </form>
  </ActionModal>
}

interface CompactProps { view: ProjectView; team: TeamView; hub: HubView; member: Member; seat: string; fact: ContextFact }

export function CompactContext(props: CompactProps) {
  const [open, show] = useState(false)
  return <>
    <Button size="sm" onClick={() => show(true)}>{t('Compact context')}</Button>
    {open && <CompactForm {...props} close={() => show(false)} />}
  </>
}
