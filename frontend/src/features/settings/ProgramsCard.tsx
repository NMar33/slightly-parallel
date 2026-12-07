import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Bot } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '../../components/primitives'
import { Confirm } from '../../components/Confirm'
import { CopyButton } from '../../components/CopyButton'
import { ErrorBanner, LoadingSkeleton } from '../../components/states'
import { LABEL } from '../../components/ui'
import { getJson, postJson } from '../../lib/getJson'
import { FIELD } from '../promptlib/taskstyle'
import { formatStamp } from '../../utils/dateUtils'
import { t } from '../../i18n/scope/system'

/**
 * Programs — participants that are not chats (the test hub first): each
 * connects through the MCP server with its own key, reads its mailbox and
 * answers the messages sent to it. The operator connects one here (or
 * `sp.py program add`), sees its last call, copies its MCP config and
 * revokes its key. The key is shown once, after connecting.
 */

export interface Program {
  id: string
  name: string
  about: string
  created_at: string
  revoked_at: string
  last_action_at: string
  last_action: string
  key_file: string
  config: unknown
}

interface Listing {
  programs: Program[]
  limits: { reply_window_days: number; replies_per_message: number; messages_per_minute: number }
}

interface Made extends Program {
  key: string
}

export const PROGRAMS_KEY = ['programs'] as const
const COPY = 'inline-flex items-center gap-4 text-11 font-mono text-tertiary hover:text-brand'

const configText = (config: unknown) => JSON.stringify(config, null, 2)

export function ProgramsCard() {
  const queryClient = useQueryClient()
  const list = useQuery({
    queryKey: PROGRAMS_KEY,
    queryFn: ({ signal }) => getJson<Listing>('/api/programs', signal),
  })
  const [name, setName] = useState('')
  const [about, setAbout] = useState('')
  const [made, setMade] = useState<Made | null>(null)
  const [revoking, setRevoking] = useState('')

  const add = useMutation({
    mutationFn: () => postJson<Made>('/api/programs', { name: name.trim(), about: about.trim() }),
    onSuccess: (got) => {
      setMade(got)
      setName('')
      setAbout('')
      void queryClient.invalidateQueries({ queryKey: PROGRAMS_KEY })
    },
    onError: (e: Error) => toast.error(e.message),
  })
  const revoke = useMutation({
    mutationFn: (who: string) => postJson<Program>(`/api/programs/${encodeURIComponent(who)}/revoke`, {}),
    onSuccess: (got) => {
      setRevoking('')
      if (made?.id === got.id) setMade(null)
      void queryClient.invalidateQueries({ queryKey: PROGRAMS_KEY })
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const limits = list.data?.limits
  return (
    <section className="rounded-card border border-border-subtle bg-surface p-24 flex flex-col gap-12">
      <div className="flex items-baseline gap-10 flex-wrap">
        <h2 className="text-16 font-semibold text-primary inline-flex items-center gap-6">
          <Bot size={16} className="text-brand" aria-hidden /> {t('Programs')}
        </h2>
        <span className="text-11 text-tertiary">
          {t('A program reads its mailbox and answers the messages sent to it, through the MCP server. It never writes first.')}
        </span>
      </div>

      {list.isError && <ErrorBanner title={t('Could not load the programs')} hideDismiss />}
      {list.isLoading && <LoadingSkeleton variant="row" count={2} />}
      {list.data && list.data.programs.length === 0 && (
        <p className="text-12 text-secondary">{t('No programs are connected.')}</p>
      )}
      {list.data && list.data.programs.length > 0 && (
        <ul className="flex flex-col divide-y divide-border-subtle rounded-input border border-border-subtle bg-elevated">
          {list.data.programs.map((p) => (
            <li key={p.id} className="flex flex-col gap-6 px-12 py-8 text-12">
              <div className="flex items-center gap-10 flex-wrap">
                <span className="font-mono text-primary font-medium">{p.id}</span>
                {p.about && <span className="text-secondary min-w-0">{p.about}</span>}
                <span className="font-mono text-10 text-tertiary">
                  {t('connected {date}', { date: formatStamp(p.created_at) })}
                </span>
                {p.revoked_at && (
                  <span className="font-mono text-10" style={{ color: 'var(--status-red)' }}>
                    {t('revoked {date}', { date: formatStamp(p.revoked_at) })}
                  </span>
                )}
                <span className="font-mono text-10 text-tertiary">
                  {p.last_action_at
                    ? t('last call {date} · {action}', { date: formatStamp(p.last_action_at), action: p.last_action })
                    : t('no call yet')}
                </span>
                {!p.revoked_at && (
                  <span className="ml-auto inline-flex items-center gap-12">
                    <CopyButton text={configText(p.config)} title={t('Copy the MCP config')}
                      label={t('MCP config')} className={COPY} />
                    <Button variant="danger-text" size="bare" onClick={() => setRevoking(p.id)}>
                      {t('Revoke')}
                    </Button>
                  </span>
                )}
              </div>
              <span className="font-mono text-10 text-tertiary break-all" title={t('Key file')}>{p.key_file}</span>
              {revoking === p.id && (
                <Confirm
                  text={t('Revoke the key of {id}? Its next call is refused. Its messages and its log stay.', { id: p.id })}
                  action={t('Revoke')}
                  busy={revoke.isPending}
                  onYes={() => revoke.mutate(p.name)}
                  onNo={() => setRevoking('')}
                />
              )}
            </li>
          ))}
        </ul>
      )}

      {made && (
        <div role="status" className="flex flex-col gap-8 rounded-input border border-brand bg-elevated px-12 py-10">
          <span className="text-12 text-primary">
            {t('{id} is connected. Its key is shown this once; it is also in the key file, readable by you only.', { id: made.id })}
          </span>
          <div className="flex items-center gap-8 min-w-0">
            <span className={`${LABEL} w-[72px] shrink-0`}>{t('Key')}</span>
            <code className="font-mono text-12 text-primary break-all min-w-0">{made.key}</code>
            <CopyButton text={made.key} title={t('Copy the key')} className={`${COPY} ml-auto`} />
          </div>
          <div className="flex items-center gap-8 min-w-0">
            <span className={`${LABEL} w-[72px] shrink-0`}>{t('Key file')}</span>
            <code className="font-mono text-12 text-secondary break-all min-w-0">{made.key_file}</code>
          </div>
          <div className="flex items-start gap-8 min-w-0">
            <span className={`${LABEL} w-[72px] shrink-0 pt-2`}>{t('MCP config')}</span>
            <pre className="m-0 flex-1 min-w-0 overflow-x-auto font-mono text-11 text-secondary">{configText(made.config)}</pre>
            <CopyButton text={configText(made.config)} title={t('Copy the MCP config')} className={COPY} />
          </div>
          <Button variant="text" size="bare" className="self-start" onClick={() => setMade(null)}>
            {t('Hide the key')}
          </Button>
        </div>
      )}

      <form
        className="grid grid-cols-[minmax(0,1fr)_minmax(0,2fr)_auto] gap-8 items-end"
        onSubmit={(e) => {
          e.preventDefault()
          if (name.trim()) add.mutate()
        }}
      >
        <label className="flex flex-col gap-4 min-w-0">
          <span className={LABEL}>{t('Name')}</span>
          <input value={name} onChange={(e) => setName(e.currentTarget.value)} placeholder="test-hub"
            className={FIELD} aria-label={t('Program name')} />
        </label>
        <label className="flex flex-col gap-4 min-w-0">
          <span className={LABEL}>{t('Description')}</span>
          <input value={about} onChange={(e) => setAbout(e.currentTarget.value)}
            placeholder={t('one line: what it does')} className={FIELD} aria-label={t('About the program')} />
        </label>
        <Button type="submit" variant="primary" size="sm" disabled={!name.trim() || add.isPending}>
          {t('Connect a program')}
        </Button>
      </form>

      {limits && (
        <p className="text-11 text-tertiary">
          {t('A program answers a message within {days} days: at most {per} answers to one message and {minute} messages a minute.', {
            days: String(limits.reply_window_days),
            per: String(limits.replies_per_message),
            minute: String(limits.messages_per_minute),
          })}
        </p>
      )}
    </section>
  )
}
