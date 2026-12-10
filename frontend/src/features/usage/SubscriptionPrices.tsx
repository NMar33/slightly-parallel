import { useState, type FormEvent } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, postJson } from '../../lib/getJson'
import { t } from '../../i18n/scope/system'
import { toolName, type Limits } from './data'

type Period = 'week' | 'month' | 'year'
interface Terms {
  tool: string
  account: string
  plan: string
  amount: string
  currency: string
  period: Period
  effective_from: string
}
interface History { prices: Terms[] }

const key = ['usage-subscriptions'] as const
const url = '/api/usage/subscriptions'
const periods: Record<Period, string> = { week: t('Weekly'), month: t('Monthly'), year: t('Yearly') }

function blank(): Terms {
  const now = new Date()
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 10)
  return { tool: 'claude-code', account: '', plan: '', amount: '', currency: '', period: 'month', effective_from: local }
}

export function SubscriptionPrices({ limits }: { limits?: Limits }) {
  const cache = useQueryClient()
  const [expanded, setExpanded] = useState(false)
  const [form, setForm] = useState<Terms>(blank)
  const [previous, setPrevious] = useState<Terms | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const q = useQuery({ queryKey: key, queryFn: ({ signal }) => getJson<History>(url, signal), enabled: expanded })
  const update = (field: keyof Terms, value: string) => {
    setForm(current => ({ ...current, [field]: value }))
    setMessage('')
  }
  const history = q.data?.prices || []
  const tools = Array.from(new Set(['claude-code', 'codex', 'opencode', ...Object.keys(limits || {}), ...history.map(r => r.tool)]))
  const accounts = Array.from(new Set([...(limits?.[form.tool]?.series || []).map(s => s.account),
    ...history.filter(row => row.tool === form.tool).map(row => row.account)].filter(Boolean)))
  async function save(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    const prior = previous?.tool === form.tool && previous.account === form.account && previous.effective_from === form.effective_from ? previous : null
    setBusy(true)
    setMessage('')
    try {
      const result = await postJson<History>(url, { terms: form, previous: prior })
      await cache.cancelQueries({ queryKey: key, exact: true })
      cache.setQueryData(key, result)
      setForm(blank())
      setPrevious(null)
      setMessage(t('Subscription price saved locally.'))
    } catch (error) {
      setMessage(error instanceof Error ? error.message : t('Could not save subscription price.'))
      void q.refetch()
    } finally {
      setBusy(false)
    }
  }
  return <details className="rounded-card border border-border-subtle bg-surface px-16 py-12" onToggle={e => setExpanded(e.currentTarget.open)}>
    <summary className="cursor-pointer">{t('Subscription prices')}</summary>
    {q.isLoading && <p>{t('Loading…')}</p>}
    {q.isError && <button type="button" onClick={() => void q.refetch()}>{t('Could not read prices. Retry')}</button>}
    {q.data && <>
      <p className="text-12 text-secondary">{t('Record what you pay for each account. Prices stay on this machine and apply from the date you choose.')}</p>
      {history.length > 0 && <ul>{history.map(row => <li key={JSON.stringify([row.tool, row.account, row.effective_from])}>
        <button type="button" disabled={busy} className="text-left hover:underline" onClick={() => { setPrevious(row); setForm({ ...row }); setMessage('') }}>
          {toolName(row.tool)} · {row.account} · {row.plan} · {row.amount} {row.currency} · {periods[row.period]} · {row.effective_from}
        </button>
      </li>)}</ul>}
      <form onSubmit={save}>
        <fieldset disabled={busy} className="flex flex-wrap items-end gap-12 py-8">
          <label>{t('Tool')} <select value={form.tool} onChange={e => { setForm({ ...form, tool: e.target.value, account: '' }); setMessage('') }}>
            {tools.map(tool => <option key={tool} value={tool}>{toolName(tool)}</option>)}</select></label>
          <label>{t('Subscription account')} <input list="usage-price-accounts" required maxLength={80} value={form.account} onChange={e => update('account', e.target.value)} /></label>
          <datalist id="usage-price-accounts">{accounts.map(a => <option key={a} value={a} />)}</datalist>
          <label>{t('Plan name')} <input required maxLength={100} value={form.plan} onChange={e => update('plan', e.target.value)} /></label>
          <label>{t('Price for the period')} <input required type="number" min="0" max="9999999999.9999" step="0.0001" value={form.amount} onChange={e => update('amount', e.target.value)} /></label>
          <label>{t('Currency code')} <input required maxLength={3} pattern="[A-Z]{3}" placeholder="USD" value={form.currency} onChange={e => update('currency', e.target.value.toUpperCase())} /></label>
          <label>{t('Billing frequency')} <select value={form.period} onChange={e => update('period', e.target.value)}>
            {Object.entries(periods).map(([p, label]) => <option key={p} value={p}>{label}</option>)}</select></label>
          <label>{t('Effective from')} <input required type="date" value={form.effective_from} onChange={e => update('effective_from', e.target.value)} /></label>
          <button type="submit" className="text-primary hover:underline">{t('Save price')}</button>
        </fieldset>
      </form>
    </>}
    {message && <p role="status">{message}</p>}
  </details>
}
