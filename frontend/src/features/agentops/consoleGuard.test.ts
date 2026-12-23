import { expect, it } from 'vitest'
import { expectConsole } from '../../test/consoleGuard'

it.fails('fails a test that prints an error it did not name', () => { console.error('Atlas') })
it.fails('fails a test that prints a warning it did not name', () => { console.warn('Atlas') })
it.fails('fails a test that prints another message beside the named one', () => {
  expectConsole('Atlas')
  console.error('Atlas')
  console.error('Vega')
})
it.fails('fails a test that names a message and does not print it', () => { expectConsole('Atlas') })

it('passes a named message with its arguments filled in', () => {
  expectConsole('console.warn: Atlas waits for Vega')
  console.warn('%s waits for %s', 'Atlas', 'Vega')
  expect(true).toBe(true)
})
