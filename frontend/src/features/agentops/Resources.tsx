import { t } from '../../i18n/scope/aqua'
import { label, Stamp } from './Display'
import { isLive, type Resource } from './registryData'
import { reasonText } from './reasons'
import type { ProjectView, TeamView } from './view'

/** What a resource is, its state and its end, worded once for the Registry table and the graph. */
export const resourceCells = (r: Resource) => ({
  kind: label(r.kind),
  status: <>{label(r.status === 'review' ? 'resource_review' : r.status)}
    {r.discrepancy && <p>{r.discrepancy === 'missing' ? label(r.discrepancy) : r.discrepancy}</p>}</>,
  expiry: r.expires_at ? <Stamp at={r.expires_at} /> : r.status !== 'candidate' && r.expires_at === null && '∞',
})

function List({ title, resources }: { title: string; resources: Resource[] }) {
  if (!resources.length) return null
  return <div>
    {title && <strong>{title}</strong>}
    <ul className="m-0 p-0 list-none">{resources.map(r => {
      const { kind, status, expiry } = resourceCells(r)
      return <li key={r.id} className="mt-4 [overflow-wrap:anywhere]">{kind} · {r.address}
        <div className="text-secondary">{status}{expiry && <div>{t('Expires')} · {expiry}</div>}</div></li>
    })}</ul>
  </div>
}

/** What nobody in this team answers for, so the view hides nothing. */
export function OtherResources({ team, view }: { team: TeamView; view: ProjectView }) {
  if (!view.registry) return <p className="mt-16 text-13">{reasonText({ reason: 'Registry is off', reason_code: 'registry_off' })}</p>
  const members = new Set(team.hubs.flatMap(hub => hub.members.map(m => m.id)))
  const rest = view.registry.resources.filter(r => isLive(r) && !members.has(r.owner ?? ''))
  if (!rest.length) return null
  return <details className="mt-16 text-12">
    <summary className="cursor-pointer">{t('No one responsible in this team')} · {rest.length}</summary>
    <List title="" resources={rest} />
  </details>
}
