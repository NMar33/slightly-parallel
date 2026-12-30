import { useQuery } from '@tanstack/react-query'
import { useEffect, useState, type ComponentProps } from 'react'
import { getJson } from '../../lib/getJson'
import { t } from '../../i18n/scope/aqua'
import { membershipKey, type MembershipAnswer } from '../agents/MembershipEditor'
import { Screen } from '../terminal/Screen'
import type { WindowViews, Link } from './windowViews'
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
  const [count, show] = useState(0)
  const [closed, close] = useState(0)
  const [replacing, warn] = useState(false)
  const [hidden, hide] = useState(false)
  const [view] = useState(() => new Mirror(show, close, link?.viewId, link?.sourceId, warn))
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
  const multiMirror = count > 1
  return <>
    <Screen {...props} mirror={view} />
    {props.visible !== false && (multiMirror || replacing) && <button type="button" data-nodrag
      className="absolute top-0 right-0 z-10 aq-tab bg-surface !text-11 !h-20 font-mono !max-w-full truncate"
      aria-expanded={multiMirror ? !hidden : undefined} disabled={!multiMirror} onClick={() => hide(!hidden)}>
      {replacing && <span role="status">{t('A participant is being replaced. Input will go to the previous participant.')}</span>}
      {replacing && multiMirror && !hidden && ' · '}
      {multiMirror && (!replacing || !hidden) && [t('Mirror'), count].join(' · ')}
    </button>}
  </>
}
