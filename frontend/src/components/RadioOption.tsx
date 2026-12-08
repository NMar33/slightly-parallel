import { t } from '../i18n/scope/shell'

export function RadioOption<T extends string>({ value, label, hint, picked, tabStop, clearable, onChange, className }: {
  value: T
  label: string
  hint?: string
  picked: boolean
  tabStop: boolean
  clearable: boolean
  onChange: (value: T) => void
  className: string
}) {
  return (
    <button type="button" role="radio" aria-checked={picked} tabIndex={tabStop ? 0 : -1}
      onKeyDown={(event) => {
        const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key]
        if (!step) return
        event.preventDefault()
        event.stopPropagation()
        const current = event.currentTarget
        const radios = Array.from(current.parentElement!.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
        const next = radios[(radios.indexOf(current) + step + radios.length) % radios.length]
        next.focus()
        if (next.getAttribute('aria-checked') !== 'true') next.click()
      }}
      title={hint ?? (picked && clearable ? t('Click again to clear') : undefined)}
      onClick={() => onChange(picked && clearable ? ('' as T) : value)}
      className={className}
    >
      {label}
    </button>
  )
}
