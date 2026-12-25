import { afterEach, expect, it, vi } from 'vitest'
import contract from '../../../../backend/backend/agentops/contract.py?raw'

/** A step may begin in any file of the launch, not only in spawn.py. */
const spawn = Object.values(import.meta.glob<string>('../../../../backend/backend/agentops/spawn*.py', { eager: true, query: '?raw', import: 'default' })).join('\n')

afterEach(() => vi.resetModules())

const all = (text: string, pattern: RegExp) => [...text.matchAll(pattern)].map(match => match[1]!)
const values = (name: string) => all(new RegExp(`^class ${name}\\(StrEnum\\):\\n((?: {4}.*\\n)+)`, 'm').exec(contract)![1]!, /= "([a-z_]+)"/g)
const item = /^class Item\(Record\):\n((?: {4}.*\n)+)/m.exec(contract)![1]!
const literal = (field: string) => all(new RegExp(`^ {4}${field}: Literal\\[([^\\]]+)\\]`, 'm').exec(item)![1]!, /"([a-z_]+)"/g)

/** Whatever a launch can carry, as the server names it: stages, steps, errors, failures and the delivery of its brief.
 *  The reasons beside them have a check of their own: backend/tests/test_agentops_reasons.py.
 *  The steps are plain strings in the spawn files. Once contract.py lists them, share a fixture as the reasons do. */
const codes = [...new Set([...literal('stage'), ...literal('delivery_status'), ...values('ErrorCode'), ...values('LaunchFailure'),
  ...all(spawn, /\w\.begin\("([a-z_]+)"/g), ...all(spawn, /\w\.step = "([a-z_]+)"/g), ...all(spawn, /failed_step="([a-z_]+)"/g)])]

it.each(['en', 'ru'] as const)('has words for every code a launch can carry, in %s', async lang => {
  vi.resetModules()
  const i18n = await import('../../i18n')
  await i18n.loadDictionaries()
  i18n.setLangForTests(lang)
  const { label } = await import('./Display')
  expect(codes).toEqual(expect.arrayContaining(['planned', 'preflight', 'checkout', 'directory', 'identity', 'brief', 'cli_unavailable', 'identity_unconfirmed', 'pending']))
  const bare = codes.filter(code => {
    const word = label(code)
    return word.includes('_') || word.includes(' · ') || (lang === 'ru' && !/[а-я]/i.test(word) && word !== 'Inherit')
  })
  expect(bare).toEqual([])
})
