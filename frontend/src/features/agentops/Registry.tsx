import { useState } from 'react'
import { Editor, ResourceActions, title } from './ResourceActions'
import { Button } from '../../components/primitives/Button'
import { TH } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { agentLabel } from '../../utils/agentLabel'
import { useCommand } from './commands'
import { label, Revision, Stamp, withId } from './Display'
import type { Candidate, RegistryData, Resource } from './registryData'
import { resourceCells } from './Resources'
import type { ProjectView } from './view'

function Details({ data, resource, who }: {
  data: RegistryData; resource: Resource; who: (id: string | null) => string
}) {
  const uses = data.uses.filter(use => use.resource_id === resource.id)
  const places = data.workspaces.filter(w => w.owned.includes(resource.id) || w.shared.includes(resource.id)
    || uses.some(use => use.workspace_id === w.id))
  return <details>
    <summary className="cursor-pointer">{resource.address}</summary>
    {resource.purpose && <p>{resource.purpose}</p>}
    <code>{resource.id}</code>
    {resource.repository && <p>{t('Repository')} · {resource.repository}</p>}
    {resource.ref && <p>{t('Branch')} · {resource.ref}</p>}
    {resource.base_sha ? <Revision value={{ sha: resource.base_sha }} title={t('Base revision')} />
      : resource.base_sha === null && resource.kind === 'worktree' && <p>{t('Base unknown')}</p>}
    <p>{t('Created')} · <Stamp at={resource.created_at} /> {resource.creator && who(resource.creator)}</p>
    {!!resource.work_ids?.length && <p>{t('Work')} · {resource.work_ids.join(', ')}</p>}
    {uses.map(use => <p key={use.id}>{t('Used by')} · {who(use.agent_id)} {use.workspace_id}</p>)}
    {places.map(w => <div key={w.id}>
      <strong>{w.owned.includes(resource.id) ? t('Owned resource') : w.shared.includes(resource.id)
        ? t('Shared dependency') : label('workspace')}</strong>
      <p>{[w.id, w.directory, w.repository, w.ref, w.base_sha].filter(Boolean).join(' · ')}</p>
      {w.writer_id && <p>{t('Writer')} · {who(w.writer_id)}</p>}
    </div>)}
    {!!resource.history?.length && <>
      <strong>{t('Ownership history')}</strong>
      {resource.history.map(h => <p key={h.version}><Stamp at={h.at} /> · {who(h.owner)}</p>)}
    </>}
  </details>
}

function ScanControl({ view }: { view: ProjectView }) {
  const command = useCommand(view.project)
  const permission = view.permission('project', 'scan')
  if (!permission.allowed && !permission.reason) return null
  return <>
    <Button disabled={command.isPending || !permission.allowed} onClick={() => command.mutate({
      op: 'ops_resource', body: { action: 'scan' },
    })}>{t('Check now')}{command.isPending && '…'}</Button>
    {permission.reason && <span>{permission.reason}</span>}
    {command.refusal && <span role="alert">{command.refusal}</span>}
  </>
}

function Candidates({ scan, view, who }: {
  scan: NonNullable<RegistryData['scan']>; view: ProjectView; who: (id: string | null) => string
}) {
  const [chosen, choose] = useState<Candidate>()
  const access = view.permission('project', 'register')
  return <>
    {/* The row leaves the list once it is saved. The window stays in place to say so. */}
    {chosen && <Editor view={view} who={who} candidate={chosen} action="register" close={() => choose(undefined)} />}
    {!!scan.candidates?.length && <div className="overflow-x-auto">
      <table className="w-full text-12 tabular text-left">
        <caption className="text-13 text-left font-medium">{t('Unregistered resources')}</caption>
        <thead className={TH + " [&_th]:px-10 [&_th]:py-6"}><tr>
          <th>{t('Type')}</th><th>{t('Resource')}</th><th>{t('Repository')}</th><th>{t('Last released')}</th>
          {access.allowed && <th>{t('Actions')}</th>}
        </tr></thead>
        <tbody>{scan.candidates.map((row, i) => <tr key={i} className="border-t border-border-subtle align-top [&_td]:px-10 [&_td]:py-6 [overflow-wrap:anywhere]">
          <td>{label(row.kind)}</td><td>{row.address}</td><td>{row.repository || '—'}</td>
          <td>{row.released_at ? <Stamp at={row.released_at} /> : '—'}</td>
          {access.allowed && <td><Button onClick={() => choose(row)}>{title('register_candidate')}</Button></td>}
        </tr>)}</tbody>
      </table>
    </div>}
  </>
}

export function Registry({ view, settings }: { view: ProjectView; settings: () => void }) {
  const data = view.registry
  const scan = data?.scan
  const who = (id: string | null) => {
    if (!id) return t('Unknown')
    const name = agentLabel({ agent_id: id, agent_name: data?.names.get(id) })
    return withId({ id, name })
  }
  return <>
    <div className="flex flex-wrap items-center gap-8">
      <Button onClick={settings}>{t('Registry settings')}</Button>
      {data && <ResourceActions view={view} who={who} />}
      {data && <ScanControl key={view.project} view={view} />}
      {!data && t('Off')}
      {data && view.settings.scan_active === false && t('Automatic scans are off')}
      {scan && <span role={scan.status === 'error' ? 'alert' : 'status'}>
        {label(scan.status)} {scan.at && <Stamp at={scan.at} ago />}
        {scan.errors > 0 && <> · {t('Scan errors')} · {scan.errors}</>}
      </span>}
    </div>
    {scan && <Candidates key={view.project} scan={scan} view={view} who={who} />}
    {data && (!data.resources.length ? <p>{t('No resources registered')}</p> :
      <div className="overflow-x-auto">
        <table className="w-full text-12 tabular text-left">
          <thead className={TH + " [&_th]:px-10 [&_th]:py-6"}><tr>
            <th>{t('Type')}</th><th>{t('Resource')}</th><th>{t('Status')}</th>
            <th>{t('Responsible agent')}</th><th>{t('Users')}</th><th>{t('Expires')}</th><th>{t('Actions')}</th>
          </tr></thead>
          <tbody>{data.resources.map(r => [r, resourceCells(r)] as const).map(([r, cells]) => <tr key={r.id} className="border-t border-border-subtle align-top [&_td]:px-10 [&_td]:py-6">
            <td>{cells.kind}</td>
            <td className="min-w-96 [overflow-wrap:anywhere]"><Details resource={r} data={data} who={who} /></td>
            <td>{cells.status}</td>
            <td>{r.owner ? who(r.owner) : r.status === 'candidate' ? '—' : t('Unknown')}</td>
            <td>{r.remaining_users}</td>
            <td>{cells.expiry}</td>
            <td><ResourceActions view={view} resource={r} who={who} /></td>
          </tr>)}</tbody>
        </table>
      </div>)}
  </>
}
