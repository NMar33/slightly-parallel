import { useId, useState } from 'react'
import { t } from '../i18n'

type Control = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement

function problem(control: Control) {
  const { validity } = control
  if (validity.badInput) return t('Enter a valid value.')
  if (validity.valueMissing) return t('Fill in this field.')
  if (control instanceof HTMLInputElement) {
    if (validity.rangeUnderflow) return t('Enter {min} or more.', { min: control.min })
    if (validity.rangeOverflow) return t('Enter {max} or less.', { max: control.max })
    if (validity.stepMismatch) return t('Use increments of {step}.', { step: control.step || '1' })
    if (validity.patternMismatch && control.title) return control.title
  }
  return t('Enter a valid value.')
}

/** Report the first invalid field in the form, in the interface language. */
export function useFormValidation() {
  const id = useId()
  const [issue, setIssue] = useState<{ name: string; message: string } | null>(null)
  const clear = () => setIssue(null)
  function reject(form: HTMLFormElement, name: string, message: string, field = form.elements.namedItem(name)): false {
    setIssue({ name, message })
    if (field instanceof HTMLElement) field.focus()
    return false
  }
  /** A long form with one message for all its fields says with `describe` which field it means. */
  function validate(form: HTMLFormElement, describe?: (field: Control) => string) {
    for (const field of Array.from(form.elements)) {
      if ((field instanceof HTMLInputElement || field instanceof HTMLSelectElement || field instanceof HTMLTextAreaElement)
        && field.willValidate && !field.validity.valid) return reject(form, field.name, [describe?.(field), problem(field)].filter(Boolean).join(' · '), field)
    }
    clear()
    return true
  }
  function field(name: string) {
    return issue?.name === name
      ? { name, 'aria-invalid': true as const, 'aria-describedby': id,
          style: { borderWidth: 1, borderStyle: 'solid' as const, borderColor: 'var(--status-red)' } }
      : { name }
  }
  const error = issue && <p id={id} role="alert" className="m-0 col-span-full basis-full text-12 text-status-red">{issue.message}</p>
  const errorFor = (name: string) => issue?.name === name ? error : null
  return { field, validate, reject, clear, error, errorFor }
}
