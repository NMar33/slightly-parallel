import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Star } from 'lucide-react'

import { api, qk } from '../../../../lib/api'
import { t } from '../../../../i18n/scope/project'
import { FIELD, LABEL } from '../../../promptlib/taskstyle'

export function TaskProjects({ projects, onChange, error, saving }: {
  projects: string[]
  onChange: (projects: string[]) => void
  error: string
  saving: boolean
}) {
  const { data } = useQuery({ queryKey: qk.snapshot(), queryFn: ({ signal }) => api.snapshot(signal) })
  const [picking, setPicking] = useState<'add' | 'home' | null>(null)
  const [query, setQuery] = useState('')
  const home = projects[0]
  const needle = query.trim().toLowerCase()
  const options = (data?.projects ?? []).filter(({ code, name }) =>
    (picking === 'home' ? code !== home : !projects.includes(code))
    && (code.toLowerCase().includes(needle) || (name || '').toLowerCase().includes(needle)),
  )

  function open(mode: 'add' | 'home') {
    setQuery('')
    setPicking(mode)
  }

  function select(code: string) {
    onChange(picking === 'home'
      ? [code, ...projects.filter((project) => project !== home && project !== code)]
      : [...projects, code])
    setPicking(null)
  }

  return (
    <fieldset aria-label={t('Projects')} disabled={saving} className="flex min-w-0 flex-col gap-6">
      <div className="flex items-center gap-8 flex-wrap">
        <span className={LABEL}>{t('Projects')}</span>
        {projects.map((code) => (
          <span key={code} className="inline-flex items-center gap-4 px-8 h-24 rounded-input border border-border-default text-11 font-mono text-primary">
            {code === home ? (
              <span title={t('Home project, where the task is stored')} className="inline-flex items-center gap-4">
                <Star size={11} className="fill-current text-brand" aria-hidden />
                {code}
              </span>
            ) : code}
            <button
              type="button"
              aria-label={t('Remove {project}', { project: code })}
              className="px-2 text-tertiary hover:text-primary"
              onClick={() => code === home ? open('home') : onChange(projects.filter((project) => project !== code))}
            >×</button>
          </span>
        ))}
        <button
          type="button"
          aria-label={t('Add a project')}
          aria-expanded={picking === 'add'}
          onClick={() => open('add')}
          className="h-24 px-8 rounded-input border border-border-default text-tertiary hover:text-primary"
        >+</button>
      </div>
      {picking && (
        <div className="flex flex-col gap-4">
          {picking === 'home' && <span className="text-secondary text-11">{t('Choose a new home project')}</span>}
          <div className="flex items-center gap-6">
            <input key={picking} type="search" autoFocus aria-label={t('Search projects')} placeholder={t('Search projects')}
              className={`${FIELD} flex-1 min-w-0`} value={query}
              onChange={(event) => setQuery(event.target.value)} />
            <button type="button" onClick={() => setPicking(null)} className="text-11 text-tertiary hover:text-primary">
              {t('Cancel')}
            </button>
          </div>
          <ul className="max-h-120 overflow-y-auto">
            {options.map(({ code, name }) => (
              <li key={code}>
                <button type="button" aria-label={code} onClick={() => select(code)}
                  className="w-full flex items-center gap-6 px-8 py-3 rounded-input text-left text-primary hover:bg-hover text-11">
                  <span className="font-mono">{code}</span>
                  {name && name !== code && <span className="text-tertiary truncate">{name}</span>}
                </button>
              </li>
            ))}
          </ul>
          {options.length === 0 && <span className="text-tertiary text-11">{t('No projects found')}</span>}
        </div>
      )}
      {error && <p role="alert" className="text-status-red text-11">{error}</p>}
    </fieldset>
  )
}
