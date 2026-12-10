import { useState, type FormEvent, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, postJson } from '../../lib/getJson'
import { useFormValidation } from '../../hooks/useFormValidation'
import { Button } from '../../components/primitives/Button'
import { FIELD, LABEL } from '../../components/ui'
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
const inputClass = `${FIELD} w-full min-w-0`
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
  const validation = useFormValidation()
  const q = useQuery({ queryKey: key, queryFn: ({ signal }) => getJson<History>(url, signal), enabled: expanded })
  const update = (field: keyof Terms, value: string) => {
    setForm(current => ({ ...current, [field]: value }))
    setMessage('')
  }
  const history = q.data?.prices || []
  const tools = Array.from(new Set(['claude-code', 'codex', 'opencode', ...Object.keys(limits || {}), ...history.map(r => r.tool)]))
  const accounts = Array.from(new Set([...(limits?.[form.tool]?.series || []).map(s => s.account),
    ...history.filter(row => row.tool === form.tool).map(row => row.account)].filter(Boolean)))
  const priceField = (name: keyof Terms, label: string, input: ReactNode) => (
    <div className="min-w-0">
      <label className="flex flex-col gap-4"><span className={LABEL}>{label}</span>{input}</label>
      {validation.errorFor(name)}
    </div>
  )
  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (busy || !validation.validate(e.currentTarget)) return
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
        <button type="button" disabled={busy} className="text-left hover:underline" onClick={() => { setPrevious(row); setForm({ ...row }); setMessage(''); validation.clear() }}>
          {toolName(row.tool)} · {row.account} · {row.plan} · {row.amount} {row.currency} · {periods[row.period]} · {row.effective_from}
        </button>
      </li>)}</ul>}
      <form className="@container" noValidate onSubmit={save} onChange={validation.clear}>
        <fieldset disabled={busy} className="grid grid-cols-1 @[320px]:grid-cols-2 @[670px]:grid-cols-4 gap-12 py-8">
          {priceField('tool', t('Tool'), <select className={inputClass} value={form.tool} onChange={e => { setForm({ ...form, tool: e.target.value, account: '' }); setMessage('') }}>
            {tools.map(tool => <option key={tool} value={tool}>{toolName(tool)}</option>)}</select>)}
          {priceField('account', t('Subscription account'), <input className={inputClass} {...validation.field('account')} list="usage-price-accounts" required maxLength={80} value={form.account} onChange={e => update('account', e.target.value)} />)}
          <datalist id="usage-price-accounts">{accounts.map(a => <option key={a} value={a} />)}</datalist>
          {priceField('plan', t('Plan name'), <input className={inputClass} {...validation.field('plan')} required maxLength={100} value={form.plan} onChange={e => update('plan', e.target.value)} />)}
          {priceField('amount', t('Price for the period'), <input className={inputClass} {...validation.field('amount')} required type="number" min="0" max="9999999999.9999" step="0.0001" value={form.amount} onChange={e => update('amount', e.target.value)} />)}
          {priceField('currency', t('Currency code'), <input className={inputClass} {...validation.field('currency')} required maxLength={3} pattern="[A-Z]{3}" title={t('Enter three letters, for example USD.')} placeholder="USD" value={form.currency} onChange={e => update('currency', e.target.value.toUpperCase())} />)}
          {priceField('period', t('Billing frequency'), <select className={inputClass} value={form.period} onChange={e => update('period', e.target.value)}>
            {Object.entries(periods).map(([p, label]) => <option key={p} value={p}>{label}</option>)}</select>)}
          {priceField('effective_from', t('Effective from'), <input className={inputClass} {...validation.field('effective_from')} required type="date" value={form.effective_from} onChange={e => update('effective_from', e.target.value)} />)}
          <Button type="submit" className="self-end justify-self-start" size="sm" variant="primary">{t('Save price')}</Button>
        </fieldset>
      </form>
    </>}
    {message && <p role="status">{message}</p>}
  </details>
}
