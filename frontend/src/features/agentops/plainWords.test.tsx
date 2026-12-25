import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'

afterEach(() => { cleanup(); vi.resetModules() })

async function russian() {
  vi.resetModules()
  const i18n = await import('../../i18n')
  await i18n.loadDictionaries()
  i18n.setLangForTests('ru')
}

it('explains a change without the server’s own codes', async () => {
  await russian()
  const { Affected } = await import('./GraphReview')
  const { projectView } = await import('./snapshot')
  render(<Affected view={projectView(fixture)} changes={[
    { type: 'Hub', id: 'h', version: 1, reason: 'created', after: { name: 'Vega', purpose: 'work' } },
    { type: 'Participation', id: 'p', version: 1, reason: 'replacement', after: {} },
    { type: 'Role', id: 'r', version: 1, reason: 'updated', after: { name: 'Sol', fields: { duties: ['Read', 'Write'], enabled: true, origin: 'Nova' } } },
    { type: 'Grant', id: 'g', version: 1, reason: 'granted', after: { issuer: 'operator', scope: { projects: ['app'], limits: {}, answer_classes: [] } } },
    { type: 'Team', id: 't', version: 2, reason: 'add_project Team t t', after: { name: 'Astra' } },
    { type: 'Something', id: 's', version: 1, reason: 'something_new', after: {} },
  ] as never} />)
  const [hub, seat, role, grant, team, other] = screen.getAllByRole('listitem').map(row => within(row))
  expect(hub!.getByText(/Создано/)).toHaveTextContent('Vega · Создано')
  expect(hub!.getByText('Работа')).toBeVisible()
  expect(seat!.getByText(/Новый участник/)).toHaveTextContent('Участник · Новый участник')
  expect(role!.getByText('Инструкции · Read, Write / Внутреннее ревью · Включено / Происхождение · Nova')).toBeVisible()
  expect(grant!.getByText('Оператор')).toBeVisible()
  expect(grant!.getByText('Проекты · app')).toBeVisible()
  expect(team!.getByText(/Добавить в проект/)).toHaveTextContent('Astra · Добавить в проект')
  expect(other!.getByText(/something_new/)).toHaveTextContent('Something · something_new')
})

it('shows a record once when one edit touched it twice, with its role and reason in words', async () => {
  await russian()
  const { Affected } = await import('./GraphReview')
  const { projectView } = await import('./snapshot')
  const view = { ...projectView(fixture), roles: [{ id: 'coordinator', name: 'Координатор' }] }
  render(<Affected view={view as never} changes={[
    { type: 'Team', id: 't', version: 13, reason: 'add_project', after: { name: 'Astra' } },
    { type: 'Team', id: 't', version: 14, reason: 'add_project Team t', after: { name: 'Astra' } },
    { type: 'Participation', id: 'p', version: 1, reason: 'replacement', after: {} },
    { type: 'Participation', id: 'p', version: 2, reason: 'workspace', after: {} },
    { type: 'AgentRole', id: 'r', version: 2, reason: 'role_changed', after: { role_id: 'coordinator' } },
    { type: 'Assignment', id: 'a', version: 3, reason: 'handover', after: { reason: 'Replaced' } },
    { type: 'Request', id: 'q', version: 3, reason: 'transfer', after: { reason: 'No available participant', reason_code: 'no_available_participant' } },
  ] as never} />)
  const rows = screen.getAllByRole('listitem')
  expect(rows).toHaveLength(6)
  expect(rows[0]).toHaveTextContent('Версия 14')
  expect(rows[3]).toHaveTextContent('Координатор')
  expect(rows[3]).not.toHaveTextContent('coordinator')
  expect(rows[4]).toHaveTextContent('Заменено')
  expect(rows[5]).toHaveTextContent('Нет свободного участника')
})

const queued = { status: 'queued', reason: 'No available participant', reason_code: 'no_available_participant' }
const row = (version: number, reason: string, after: object) => ({ type: 'Request', id: 'q', version, reason, after })
it.each([
  ['a new one waits for a reviewer', [row(1, 'submitted', { status: 'queued', reason: null }), row(2, 'queued', queued)],
    ['Поставлено в очередь', 'Версия 2', 'В очереди', 'Нет свободного участника']],
  ['a new one is taken at once', [row(1, 'submitted', { status: 'queued' }), row(2, 'assigned', { status: 'assigned' })], ['Запрос · Назначено', 'Версия 2']],
  ['a new one is not handed out yet', [row(1, 'submitted', { status: 'queued' })], ['Запрос · Создано', 'В очереди']],
  ['one is transferred', [row(4, 'transfer', { status: 'queued' }), row(5, 'assigned', { status: 'assigned' })], ['Запрос · Передано', 'Версия 5', 'Назначено']],
  ['one replaces another', [row(1, 'replacement', { status: 'queued' }), row(2, 'queued', queued)],
    ['Запрос · Заменено', 'Версия 2', 'Нет свободного участника']],
] as [string, object[], string[]][])('shows a request once, by what happens to it: %s', async (_, changes, texts) => {
  await russian()
  const { Affected } = await import('./GraphReview')
  const { projectView } = await import('./snapshot')
  render(<Affected view={projectView(fixture)} changes={changes as never} />)
  const only = screen.getByRole('listitem')
  for (const text of texts) expect(only).toHaveTextContent(text)
  expect(only).not.toHaveTextContent(/submitted|transfer|replacement/)
})

it('says in words what else an edit does along the way', async () => {
  await russian()
  const { Affected } = await import('./GraphReview')
  const { projectView } = await import('./snapshot')
  const changes = [['Work', 'work'], ['Attempt', 'reserved'], ['Assignment', 'stopped'], ['Work', 'cancel'], ['Request', 'archive'],
    ['Connection', 'archive'], ['Subscription', 'archive'], ['Team', 'pause'], ['Team', 'archive']]
  render(<Affected view={projectView(fixture)} changes={changes.map(([type, reason], i) => ({ type, id: 'x' + i, version: 1, reason, after: {} })) as never} />)
  expect(screen.getAllByRole('listitem').map(item => item.textContent!.replace(/^.*? · | x\d.*$/g, ''))).toEqual([
    'Создано', 'Зарезервировано', 'Отменено', 'Отменено', 'Отменено', 'Связь отключена', 'Отписан', 'Приостановить', 'Архивировать команду'])
})

it('names on the graph the outcome of a finished review', async () => {
  await russian()
  const { routeStatus } = await import('./Activity')
  const review = (reason: string) => routeStatus([{ status: 'completed', reason, round: 1 }] as never)
  expect(review('changes')).toBe('R1 · Нужны изменения')
  expect(review('pass')).toBe('R1 · PASS')
  expect(review('Decision: go on')).toBe('R1 · Завершено')
})

it.each(['Требуется сверка', 'Reconciliation needed'])('shows an unsettled launch in Russian when its record says «%s»', async reconciliation => {
  await russian()
  const { ItemResult } = await import('./LaunchResults')
  render(<ItemResult item={{ key: 'v', name: 'Vega', stage: 'identity', parameters: {}, reconciliation, reconciliation_code: 'reconciliation_needed' }} />)
  expect(screen.getByText(/Требуется сверка/)).toBeInTheDocument()
  expect(screen.queryByText(/Reconciliation needed/)).toBeNull()
})

it('names the fields of a role', async () => {
  await russian()
  const { roleLabel } = await import('./RoleFields')
  expect(['origin', 'count', 'enabled'].map(roleLabel)).toEqual(['Происхождение', 'Число внутренних ревьюеров', 'Внутреннее ревью'])
})

it('names the next step and the project a reason is about, and keeps an unknown step as sent', async () => {
  await russian()
  const { nextStep, reasonText } = await import('./reasons')
  expect(nextStep({ next_step: 'x', next_step_code: 'use_separate_copy' })).toMatch(/^Используйте отдельную копию/)
  expect(nextStep({ next_step: 'Ask Nova' })).toBe('Ask Nova')
  expect(nextStep({})).toBeUndefined()
  expect(reasonText({ reason: 'x', reason_code: 'preview_changed', reason_args: { fields: 'names, base_sha' } })).toMatch(/Имя по шаблону, base_sha$/)
  expect(reasonText({ reason: 'x', reason_code: 'registry_off_in', reason_args: { project: 'app' } })).toBe('Registry выключен в проекте app')
})
