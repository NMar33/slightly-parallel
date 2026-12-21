import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type ComponentProps } from 'react'
import { getJson } from '../../lib/getJson'
import { t } from '../../i18n/scope/aqua'
import { membershipKey, type MembershipAnswer } from '../agents/MembershipEditor'
import { Screen } from '../terminal/Screen'
import type { WindowViews, Link } from './windowViews'
import { relativeTime } from '../../utils/dateUtils'
import { terminalKey, useTerminalFacts } from './snapshot'
import { Mirror } from './mirror'

export function useMembership(agentId: string, enabled: boolean) {
  return useQuery({
    queryKey: membershipKey(agentId),
    queryFn: ({ signal }) => getJson<MembershipAnswer>(`/api/agents/${encodeURIComponent(agentId)}/membership`, signal),
    enabled, retry: false,
  })
}

export default function MirrorScreen({ agentId, link, views, ...props }: ComponentProps<typeof Screen> & {
  agentId: string; link?: Link; views?: WindowViews
}) {
  const client = useQueryClient()
  const [count, show] = useState(0)
  const [closed, close] = useState(0)
  const [replacing, warn] = useState(false)
  const [hidden, hide] = useState(false)
  const [view] = useState(() => new Mirror(show, close, link?.viewId, link?.sourceId, warn))
  const { data } = useMembership(agentId, props.visible !== false && !closed)
  useEffect(() => {
    if (closed === 4403 && link) views?.close(link)
  }, [closed, link, views])
  useEffect(() => {
    views?.register(props.sid, props.project ?? '', view.id, closed ? 0 : count)
    return () => views?.register(props.sid, props.project ?? '', view.id, 0)
  }, [props.sid, props.project, view, views, closed, count])
  if (closed) return <div role="alert" className="p-12 text-12 text-secondary">{closed === 4410
    ? t('This view is unavailable. The terminal is still running. Reload the page or reopen it.')
    : t('Access to this view was revoked. Check project membership.')}</div>
  const home = data?.agent_id === agentId && data.home
  const mirror = link || count > 1 || (home && props.project !== home)
  return <>
    <Screen {...props} mirror={view} onFocus={() => {
      props.onFocus?.()
      if (mirror && !hidden && props.visible !== false && props.project) {
        void client.refetchQueries({ type: 'active', queryKey: terminalKey(props.project, props.sid, agentId, 'terminal_id') },
          { cancelRefetch: false })
      }
    }} />
    {props.visible !== false && (mirror || replacing) && <button type="button" data-nodrag
      className="absolute top-0 right-0 z-10 aq-tab bg-surface !text-11 !h-20 font-mono !max-w-full truncate"
      aria-expanded={mirror ? !hidden : undefined} disabled={!mirror} onClick={() => hide(!hidden)}>
      {replacing && <span role="status">{t('A participant is being replaced. Input will go to the previous participant.')}</span>}
      {replacing && mirror && !hidden && ' · '}
      {mirror && (!replacing || !hidden) && <>
        {[t('Mirror'), count || null, !hidden && t('Opened via {project}', { project: props.project ?? '' }),
          !hidden && home && t('Home project: {project}', { project: home })].filter(Boolean).join(' · ')}
        {!hidden && props.project && <SessionFacts project={props.project} sid={props.sid} agent={agentId} />}
      </>}
    </button>}
  </>
}

function SessionFacts({ project, sid, agent }: { project: string; sid: string; agent: string }) {
  const facts = useTerminalFacts(project, sid, agent, 'terminal_id')
  if (!facts.isSuccess || facts.isFetching) return null
  const s = facts.data
  const at = s.last_write_at && new Date(s.last_write_at)
  return <>
    {s.cwd && <span title={s.cwd}> · {t('Confirmed working directory')}
      {s.working_project && <> · {t('Directory project: {project}', { project: s.working_project })}</>}
    </span>}
    {s.last_write_source === 'capture' && s.last_write_project && at && Number.isFinite(at.getTime()) &&
      <> · {t('Last recorded turn (capture): {project}, {time}', { project: s.last_write_project, time: relativeTime(at) })}</>}
  </>
}
