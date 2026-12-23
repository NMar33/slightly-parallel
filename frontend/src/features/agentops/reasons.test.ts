import { afterEach, expect, it } from 'vitest'
import codes from '../../../../backend/tests/fixtures/agentops_reasons.json'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { DICTS, loadDictionaries, setLangForTests } from '../../i18n'
import { REASONS, reasonText } from './reasons'
import { projectView } from './snapshot'

afterEach(() => setLangForTests('en'))

const team = fixture.objects.find(o => o.type === 'Team')!
const slots = (text: string) => (text.match(/\{\w+\}/g) ?? []).sort()

it('knows every code of the server, no other, and the same words', () => {
  expect(Object.keys(REASONS).sort()).toEqual(Object.keys(codes).sort())
  for (const [code, text] of Object.entries(codes)) expect(REASONS[code]!({}), code).toBe(text)
})

it('translates every reason and keeps what the server puts into it', async () => {
  await loadDictionaries()
  for (const text of Object.values(codes)) {
    const russian = String(DICTS.reasons?.[text] ?? '')
    expect(russian, text).toMatch(/[а-яё]/i)
    expect(slots(russian), text).toEqual(slots(text))
  }
})

it('shows the server text when it has no code, or one that is not known here', () => {
  expect(reasonText({ reason: 'Expected distinct item keys' })).toBe('Expected distinct item keys')
  expect(reasonText({ reason: 'Something new', reason_code: 'something_new' })).toBe('Something new')
  expect(reasonText({ reason: 'Something new', reason_code: 'toString' })).toBe('Something new')
  expect(reasonText({ reason: 'Choose a replacement for Vega', reason_code: 'choose_replacement' })).toBe('Choose a replacement for Vega')
  expect(reasonText({ reason: null })).toBeUndefined()
})

it('names a permission in words and leaves the operator’s words alone', async () => {
  await loadDictionaries()
  setLangForTests('ru')
  expect(reasonText({ reason: 'x', reason_code: 'decision', reason_args: { decision: 'Take the risk' } })).toBe('Решение: Take the risk')
  expect(reasonText({ reason: 'x', reason_code: 'active_grant_required', reason_args: { action: 'graph' } })).toMatch(/^Нужно действующее право: (?!graph)/)
})

it('translates a closed action together with its next step', async () => {
  await loadDictionaries()
  setLangForTests('ru')
  const view = projectView({ ...fixture, actions: { [team.id]: { allowed: [], blocked: { spawn: {
    reason: 'Team is paused', reason_code: 'team_paused', next_step: 'Resume the team first', next_step_code: 'resume_team_first' } } } } })
  expect(view.permission(team.id, 'spawn').reason).toBe('Команда на паузе · Сначала возобновите работу команды')
  const step = projectView({ ...fixture, actions: { [team.id]: { allowed: [], blocked: { replace: {
    reason: 'Hub', next_step: 'Choose', next_step_code: 'choose_replacement', next_step_args: { participation: 'aop_1', version: '3' } } } } } })
  expect(step.permission(team.id, 'replace').reason).toBe('Hub · Выберите замену для aop_1, версия 3')
})
