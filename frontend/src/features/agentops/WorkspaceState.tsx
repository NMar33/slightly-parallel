import { t } from '../../i18n/scope/aqua'
import { Revision } from './Display'
import { reasonText, type Reasoned } from './reasons'

/** What the server found where an agent worked. It compares the folder and never asks Git about its files. */
export interface WorkspaceCheck extends Reasoned {
  state: 'present' | 'changed' | 'missing' | 'unknown'
  directory?: string
  ref?: string | null
  last_sha?: string | null
}

/** `leaving`: the terminal or the seat is about to be given up, and unsaved work with it. */
export function WorkspaceState({ check, leaving }: { check?: WorkspaceCheck | null; leaving?: boolean }) {
  if (!check || (check.state === 'present' && !leaving)) return null
  return <div className="basis-full min-w-0 text-12 break-words">
    {check.state !== 'present' && <p>{reasonText(check)}</p>}
    <p>{[check.directory, check.ref].filter(Boolean).join(' · ')}</p>
    {check.last_sha && <Revision value={{ sha: check.last_sha }} title={t('Last known commit')} />}
    {leaving && check.state !== 'missing' && <p>{t('Unsaved changes: unknown')}</p>}
  </div>
}
