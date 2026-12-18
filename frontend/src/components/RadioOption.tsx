import { t } from '../i18n/scope/shell'

export function RadioOption<T extends string>({ value, label, hint, picked, tabStop, clearable, disabled = false, onChange, className }: {
  value: T
  label: string
  hint?: string
  picked: boolean
  tabStop: boolean
  clearable: boolean
  disabled?: boolean
  onChange: (value: T) => void
  className: string
}) {
  return (
    <button type="button" role="radio" aria-checked={picked} tabIndex={tabStop && !disabled ? 0 : -1} disabled={disabled}
      onKeyDown={(event) => {
        if (disabled) return
        const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key]
        if (!step) return
        event.preventDefault()
        event.stopPropagation()
        const current = event.currentTarget
        const radios = Array.from(current.parentElement!.querySelectorAll<HTMLButtonElement>('[role="radio"]:not(:disabled)'))
        if (radios.length === 0) return
        const next = radios[(radios.indexOf(current) + step + radios.length) % radios.length]
        next.focus()
        if (next.getAttribute('aria-checked') !== 'true') next.click()
      }}
      title={hint ?? (picked && clearable ? t('Click again to clear') : undefined)}
      onClick={() => { if (!disabled) onChange(picked && clearable ? ('' as T) : value) }}
      className={`${className} disabled:opacity-50 disabled:cursor-not-allowed`}
    >
      {label}
    </button>
  )
}
