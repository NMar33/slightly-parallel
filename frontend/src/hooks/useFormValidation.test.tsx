import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { loadDictionaries, setLang } from '../i18n'
import { useFormValidation } from './useFormValidation'

function Example({ save }: { save: () => void }) {
  const validation = useFormValidation()
  return <form noValidate onChange={validation.clear} onSubmit={event => {
    event.preventDefault()
    if (validation.validate(event.currentTarget)) save()
  }}>
    <input required disabled aria-label="Disabled" />
    <input {...validation.field('amount')} aria-label="Amount" type="number" required min="2" max="6" step="2" />
    {validation.errorFor('amount')}
    <button>Save</button>
  </form>
}

it('focuses the first invalid field, describes it once, and preserves the native limits', () => {
  const save = vi.fn()
  render(<Example save={save} />)
  const amount = screen.getByLabelText('Amount')
  const submit = () => fireEvent.click(screen.getByText('Save'))
  submit()
  expect(amount).toHaveFocus()
  expect(amount).toHaveAttribute('aria-invalid', 'true')
  expect(amount).toHaveAccessibleDescription('Fill in this field.')
  for (const [value, message] of [['1', 'Enter 2 or more.'], ['7', 'Enter 6 or less.'], ['3', 'Use increments of 2.']]) {
    fireEvent.change(amount, { target: { value } })
    expect(screen.queryByRole('alert')).toBeNull()
    submit()
    expect(amount).toHaveAccessibleDescription(message)
  }
  expect(save).not.toHaveBeenCalled()
  fireEvent.change(amount, { target: { value: '4' } })
  submit()
  expect(save).toHaveBeenCalledOnce()
  expect(amount).not.toHaveAttribute('aria-invalid')
})

it('reports the error in the interface language', async () => {
  await loadDictionaries()
  setLang('ru')
  try {
    render(<Example save={vi.fn()} />)
    fireEvent.click(screen.getByText('Save'))
    expect(screen.getByLabelText('Amount')).toHaveAccessibleDescription('Заполните это поле.')
  } finally { setLang('en') }
})
