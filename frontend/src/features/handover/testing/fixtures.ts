/**
 * Invented records for the tests of the Control Center and the task window:
 * a snapshot as GET /api/control-center answers it and a task's thread as
 * GET /api/tasks/{id}/thread does (note nt_34ba2cd5 v7).
 */

import type {
  ChoiceQuestionView, ControlCenterBatchView, ControlCenterCardView, ControlCenterSnapshot, HandoverItemView, HumanAttention, ReviewStage, TaskThreadResponse,
} from '../contract'

const LONG_TEXT = 'Нужен каталог рецептов для учебной кухни: список блюд, карточка блюда с шагами и фильтр по времени готовки. Сейчас все сорок рецептов лежат одним длинным списком, и быстрый ужин приходится искать глазами среди пирогов и заготовок на зиму. Хочу, чтобы быстрые блюда были видны отдельно, чтобы у каждого рецепта было время, число порций и список продуктов, а шаги шли по одному, с крупным текстом, который читается с расстояния вытянутой руки. Продукты хорошо бы отмечать галочками и переносить непомеченное в список покупок. И чтобы у каждого рецепта была своя история — кто что поменял, почему убрали чеснок и сколько раз блюдо готовили.'

/** An open question as the server sends it: nothing selected yet, the agent's recommendation named. */
const q = (question_id: string, prompt: string, options: string[], recommended_idx: number | null, multi = false): ChoiceQuestionView =>
  ({ question_id, prompt, multi, options, recommended_idx, selected_indices: [] })

const leftover = (item_id: string, text: string): HandoverItemView =>
  ({ item_id, submission_id: 'sub_1', position: 0, item_kind: 'leftover', text, status: 'open', resolution: '', spawned_task_id: '', comment: '' })

function card(task_id: string, project: string, stage: ReviewStage, attention: HumanAttention, more: Partial<ControlCenterCardView>): ControlCenterCardView {
  return {
    task_id, project, task_title: `Задача ${task_id}`, task_text: 'Короткий текст задачи.', status: 'todo', priority_queue: 'p2',
    effective_origin: 'human', effective_human_attention: attention, stage, ball: 'operator', packed_in_batch_note_id: '',
    submission_id: `sub_${task_id.slice(3)}`, entry_ids: [`te_${task_id.slice(3)}`], face: 'delivery', headline: '', summary_md: '', choices: [],
    leftovers: [], before_after: null, evidence: [], has_details: false, detail_requested_at: '', item_comments: [],
    owner_agent: 'ag-00000001', role: 'working', branch: '', sha: '', lane: 'board', updated_at: '2026-12-14T11:40:00', ...more,
  }
}

export function snapshot(): ControlCenterSnapshot {
  const boards = card('tk_0000a001', 'demo-kitchen', 'to_accept', 'critical', {
    task_title: 'Каталог рецептов', task_text: LONG_TEXT, packed_in_batch_note_id: 'nt_801aa001', has_details: true, priority_queue: 'p1',
    headline: 'Каталог с фильтром по времени', summary_md: 'Из 40 рецептов 12 быстрых вынесены в отдельный список.',
    before_after: { before: 'Один длинный список из 40 рецептов.', after: 'Переключатель «Все | Быстрые».', images: [
      { id: 'im_1', url: '/api/notes/images/ni_0000000001/file', caption: 'До: 40 рецептов', slot: 'before' },
      { id: 'im_2', url: '/api/notes/images/ni_0000000002/file', caption: 'После: 12 быстрых', slot: 'after' },
    ] },
    evidence: [{ label: 'commit', value: '9a8b7c6d5', kind: 'commit' }, { label: 'note', value: 'nt_0000a009', kind: 'note' }],
    leftovers: [leftover('lf_1', 'Выровнять подписи фильтров'), leftover('lf_2', 'Подумать над архивом старых рецептов')],
  })
  const header = card('tk_0000a002', 'demo-kitchen', 'to_accept', 'critical', {
    task_title: 'Шапка страницы', packed_in_batch_note_id: 'nt_801aa001', has_details: true,
    headline: 'Четыре кнопки в шапке', summary_md: 'Поиск перенесён влево.',
  })
  const branches = card('tk_0000a003', 'demo-kitchen', 'to_accept', 'critical', {
    task_title: 'Метки для черновиков', packed_in_batch_note_id: 'nt_801aa001', headline: 'Кнопка «В черновики»', summary_md: 'Рецепт только помечается.',
  })
  const tags = card('tk_801a4c2e', 'demo-kitchen', 'to_accept', 'may_need', { packed_in_batch_note_id: 'nt_805aa002', headline: 'Теги сложности 1..3', summary_md: 'Старые значения читаются.' })
  const cookie = card('tk_801b77d0', 'demo-kitchen', 'to_accept', 'may_need', { packed_in_batch_note_id: 'nt_805aa002', headline: 'Имя файла включает дату', summary_md: 'Выгрузки не затирают друг друга.' })
  const cards: ControlCenterCardView[] = [
    card('tk_0000a004', 'demo-kitchen', 'to_launch', 'critical', { face: 'question', choices: [
      q('q_slice', 'Как показывать общий заголовок раздела внутри рецепта?', ['Свёрнутой строкой над шагами', 'Всегда разворачивать целиком', 'Не показывать'], 0),
    ] }),
    card('tk_0000a005', 'demo-notes', 'doing_blocked', 'critical', { face: 'question', priority_queue: 'p1', choices: [
      q('q_v1', 'Сохранять черновик заметки каждые 30 секунд?', ['Да, каждые 30 с', 'Не сохранять самому'], 0),
      q('q_v2', 'Разрешить выгрузку заметок без подтверждения?', ['Нет, всегда спрашивать', 'Разрешить в открытом окне'], 0),
    ] }),
    card('tk_0000a006', 'demo-site', 'to_launch', 'may_need', { face: 'question', choices: [
      q('q_sec', 'Какие разделы включить в ежедневную проверку ссылок?', ['Главная', 'Каталог и корзина', 'Старые страницы'], 0, true),
    ] }),
    card('tk_0000a007', 'demo-shop', 'doing_blocked', 'may_need', { face: 'question', choices: [
      q('q_hub', 'Когда товара на складе меньше трёх штук?', ['Скрывать товар', 'Показывать «под заказ»'], 0),
    ] }),
    card('tk_0000a008', 'demo-kitchen', 'doing_blocked', 'may_need', { face: 'question', ball: 'coordinator', effective_origin: 'agent', choices: [
      q('qc_1', 'Вынести общие типы рецепта в один файл?', ['Да, один источник типов', 'В отдельный файл'], null),
    ] }),
    card('tk_1a7e0b31', 'demo-kitchen', 'to_launch', 'internal', { face: 'proposal', effective_origin: 'agent', headline: 'Добавить проверку: в рецепте нет пустых шагов', summary_md: 'Внутренний тест каталога.' }),
    card('tk_2f6c9d04', 'demo-kitchen', 'to_accept', 'internal', { effective_origin: 'agent', headline: 'Описания восьми разделов каталога', summary_md: 'Проверка проходит без предупреждений.' }),
    card('tk_3b8e1f56', 'demo-shop', 'to_accept', 'internal', { effective_origin: 'agent', headline: 'Файл выгрузки закрывается всегда', summary_md: 'Нет предупреждения при повторе.' }),
    boards, header, branches, tags, cookie,
  ]
  const section = (c: ControlCenterCardView, slice_md: string) => ({ task_id: c.task_id, task_title: c.task_title, task_text: c.task_text, slice_md, resolved: false, resolution_label: '', card: c })
  const batches: ControlCenterBatchView[] = [
    {
      batch_id: 'ccb_1', note_id: 'nt_801aa001', project: 'demo-kitchen', stage: 'to_accept', human_attention: 'critical',
      title: 'Сдача каталога и шапки', summary: 'Проверено на демо-данных и критиком.', intro_md: 'Проверено на демо-данных и критиком **PASS**.',
      sections: [section(boards, 'Каталог разделён на два списка.'), section(header, 'Шапка страницы разгружена.'), section(branches, 'Черновики только помечаются.')],
      total_n: 3, resolved_n: 0, item_comments: [], updated_at: '2026-12-14T11:45:00',
    },
    {
      batch_id: 'ccb_2', note_id: 'nt_805aa002', project: 'demo-kitchen', stage: 'to_accept', human_attention: 'may_need',
      title: 'Быстрые фиксы без остатков', summary: 'Обе задачи прошли критика без замечаний.', intro_md: '',
      sections: [section(tags, ''), section(cookie, '')], total_n: 2, resolved_n: 0, item_comments: [], updated_at: '2026-12-14T11:42:00',
    },
  ]
  const zero = () => ({ critical: 0, may_need: 0, internal: 0 })
  return { cards, batches, counts: { my_desk: { to_launch: zero(), doing_blocked: zero(), to_accept: zero() }, coordinator: { to_launch: zero(), doing_blocked: zero(), to_accept: zero() } } }
}

/** A task's thread, with the card the snapshot holds for it as the active one. */
export function thread(taskId: string): TaskThreadResponse {
  const active = snapshot().cards.find((c) => c.task_id === taskId) ?? null
  return {
    task_id: taskId, project: active?.project ?? 'demo-kitchen', task_title: active?.task_title ?? `Задача ${taskId}`, task_text: active?.task_text ?? 'Короткий текст задачи.',
    status: 'todo', priority_queue: active?.priority_queue ?? 'p2', lane: 'board', effective_origin: 'human', effective_human_attention: active?.effective_human_attention ?? 'may_need',
    agent_state: null, assessment: null, auto_complexity: { level: 'normal', returns_n: 0, critic_rounds_n: 0, files_touched_n: 0, git_unavailable: false },
    active_card: active,
    entries: [
      { entry_id: 'te_a1', task_id: taskId, seq: 1, at: '2026-12-13T12:41:00', actor: 'ag-00000002', actor_role: 'critic', entry_class: 'progress', kind: 'critic_round', stage: '', ball: '', status: 'logged',
        supersedes_entry_id: '', superseded_by_entry_id: '', batch_note_id: '', headline: 'Второй круг критика: PASS', body_md: '', choices: [], before_after: null, evidence: [], detail_requested_at: '' },
      { entry_id: 'te_a2', task_id: taskId, seq: 2, at: '2026-12-14T11:45:00', actor: 'ag-00000003', actor_role: 'lead', entry_class: 'decision', kind: active?.face === 'delivery' ? 'delivery' : 'question', stage: active?.stage ?? 'to_accept', ball: 'operator', status: 'open',
        supersedes_entry_id: '', superseded_by_entry_id: '', batch_note_id: active?.packed_in_batch_note_id ?? '', headline: active?.headline ?? '', body_md: active?.summary_md ?? '', choices: active?.choices ?? [], before_after: null, evidence: [], detail_requested_at: '' },
    ],
    batch_slices: active?.packed_in_batch_note_id
      ? [{ note_id: active.packed_in_batch_note_id, note_title: 'Сдача каталога и шапки', intro_md: 'Проверено на демо-данных.', slice_md: 'Вырезка этой задачи.', updated_at: '2026-12-14T11:45:00' }]
      : [],
    item_comments: [],
  }
}
