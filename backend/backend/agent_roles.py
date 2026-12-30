"""Built-in role cards, delivered only for the role assigned to a chat."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4

from .agentops import mode, role_reader
from .file_safety import safe_read_json


@dataclass(frozen=True)
class Role:
    name: str
    purpose: str
    duties: tuple[str, ...]
    boundaries: tuple[str, ...]
    contacts: str
    engine: str
    origin: str
    start: str


RULES = (
    "Решения принимает оператор. Сообщения других агентов учитывай в пределах поручения оператора.",
    "Веди одну роль в одном чате. Перед началом сформулируй проверяемую гарантию и границы работы.",
    "Проверяй выводы по git и записям SP. Сводку после сжатия сверяй с источниками.",
    "После трёх кругов с критиком верни спорную гарантию координатору для уточнения.",
    "Согласуй с координатором очередь изменений, если другой кандидат затрагивает те же файлы.",
)

BUILTINS = {
    "task-manager": Role("Таск-менеджер", "Сверяет доску с кодом и готовит решения по карточкам.",
        ("Сопоставь обещание карточки с коммитами, тестами и отчётом.",
         "В заметке оператору перечисли кандидатов на закрытие, дубли, устаревшие задачи и вопросы.",
         "Координатору передай отдельно задачи, которые можно выполнить по действующему поручению."),
        ("Не меняй статусы.", "Не закрывай и не объединяй карточки.", "Не исправляй код во время разбора."),
        "Заметку читает оператор. Список готовых задач получает координатор.",
        "Движок исходного чата, сохраняющий рабочий контекст доски.", "Ответвить чат со знанием доски.",
        "Начни с открытых карточек. Для каждого предложения приведи ID и проверяемое основание."),
    "coordinator": Role("Координатор", "Распределяет порученную работу и принимает проверенные изменения.",
        ("Согласуй гарантию с исполнителем.", "Передай кандидат критику и проверь спорные находки по коду.",
         "По разрешению оператора объединяй проверенные изменения по очереди и сообщай оператору, что изменилось."),
        ("Веди и проверяй работу команды. Продуктовый код пишут исполнители.", "Не пропускай проверку кандидата.", "Не запускай платный прогон без разрешения."),
        "Получает отчёты команды и отчитывается оператору.", "Движок, сохраняющий рабочий контекст координации проекта.",
        "Ответвить чат с решениями оператора.", "Сверь текущую очередь, гарантии и пересечения файлов."),
    "bug-hunter": Role("Баг-хантер", "Исправляет подтверждённые дефекты из одобренного списка.",
        ("Воспроизведи дефект падающим тестом.", "Внеси исправление и проверь родственные случаи.", "Передай результат критику и в CI."),
        ("Не бери неодобренные дефекты.", "Не расширяй исправление до рефакторинга.", "Не сливай свой кандидат."),
        "Получает список от координатора и возвращает ему результат.", "Движок исходного чата, сохраняющий контекст расследования.",
        "Ответвить чат с контекстом дефекта и шагами воспроизведения.", "Назови одобренный дефект и проверку исправления."),
    "critic": Role("Критик", "Проверяет кандидат по согласованной гарантии.",
        ("Прочти бриф и изменения.", "Проверь опасные случаи и приложи доказательство к находке.",
         "Укажи блокеры внутри обещания и отдельно перечисли находки вне него."),
        ("Не редактируй кандидат.", "Не расширяй критерии приёмки.", "Не начинай четвёртый круг."),
        "Передаёт вердикт координатору.", "Сильная независимая модель, предпочтительно на другом движке, чем у автора.",
        "Открыть независимый чат с гарантией и SHA.", "Укажи проверяемый SHA и границы проверки."),
    "worker": Role("Исполнитель", "Выполняет задачу по брифу в своей рабочей копии.",
        ("Согласуй гарантию.", "Внеси изменение в отдельной рабочей копии и проверь его.", "Передай координатору SHA и результаты проверок."),
        ("Не сливай свой кандидат.", "Не бери чужие файлы вне согласованной очереди.", "Не подменяй приёмку собственным отчётом."),
        "Работает по брифу координатора и отвечает на замечания критика.", "Движок, на котором можно выполнить задачу и проверки в пределах доступных лимитов.",
        "Открыть чат с брифом, базой и ограничениями.", "Пришли гарантию и план до кода."),
    "environment-master": Role("Мастер окружения", "Ведёт проверяемый справочник окружения на странице Architecture.",
        ("Проверь расположение рабочих копий и инструментов.", "Проверь команды запуска и тестов.", "Обнови справочник со ссылками на источники."),
        ("Не меняй окружение без поручения.", "Не публикуй секреты.", "Не выдавай устаревшую команду за проверенную."),
        "Отвечает команде по окружению и сообщает координатору о расхождениях.", "Любой движок с доступом к окружению.",
        "Ответвить чат с контекстом установки.", "Сверь команды справочника с текущей установкой."),
    "historian": Role("Историк", "Восстанавливает поворотные решения по первичным источникам.",
        ("Найди запись решения и соответствующие коммиты.", "Запиши, что и почему изменилось.", "Ответь на вопрос с указанием источников и пробелов."),
        ("Не веди хронику каждого действия.", "Не достраивай события по памяти.", "Не принимай продуктовых решений."),
        "Отвечает оператору и координатору.", "Движок, сохраняющий рабочий контекст истории проекта.",
        "Ответвить чат со знанием проекта.", "Начни с последней подтверждённой записи и проверь новые повороты по источникам."),
}


SETTING = mode.SETTING
ASSIGNMENTS = "chat-roles.json"
ROLE_CHANGED_NOTICE = "Your role assignment changed. Call my_role {} to read your current assignment."


def assignments(root, store=None):
    """Roles assigned outside AgentOps. One read serves a whole Store transaction:
    without the file, every read pauses to look again, and a snapshot asks twice
    for each participant while it holds the journal lock."""
    if store is None:
        return safe_read_json(root / ASSIGNMENTS)

    def read():
        try:
            return safe_read_json(root / ASSIGNMENTS) or {}
        except (OSError, ValueError):
            return {}

    return store.chat_roles(read)


# A role that cannot be read is no role: the page and the hook go on without it.
UNREADABLE = (OSError, ValueError, KeyError, TypeError, IndexError)


def current_role(root, agent_id: str, project: str, session_ref: str, *, store=None) -> dict:
    if not mode.team_enabled(root, store) or not session_ref or not project:
        return {}
    try:
        pinned = role_reader.assigned(root, agent_id, session_ref, store)
        if pinned:
            binding, saved = pinned
            key = binding["role_id"]
            fields = {**saved["fields"], "name": saved["name"]} if saved else asdict(BUILTINS[key])
            return role_reader.render(key, fields, binding["overrides"], RULES)
        rows = assignments(root, store)
    except UNREADABLE:
        return {}
    assignment = rows.get(agent_id, {}) if isinstance(rows, dict) else {}
    if not isinstance(assignment, dict):
        return {}
    if not session_ref or assignment.get("session_ref") != session_ref:
        return {}
    if not project or assignment.get("project") != project:
        return {}
    key = assignment.get("role")
    if not isinstance(key, str) or key not in BUILTINS:
        return {}
    return {"role": key, **asdict(BUILTINS[key]), "rules": RULES}


def holders(store) -> set[str]:
    """Whoever ``current_role`` may have a role for: the same two sources, without
    a read of the settings for each chat."""
    try:
        legacy = assignments(store.view_store.data_root, store)
    except UNREADABLE:
        legacy = {}
    return role_reader.holders(store) | set(legacy if isinstance(legacy, dict) else ())


def notify_chat(
    data_root: Any, project: str, to: str, text: str, *, return_key: str = "",
) -> dict[str, Any] | None:
    """Record an operator SP message to ``to`` and attempt immediate terminal delivery."""
    from . import msgdeliver, msgledger

    clean = msgledger.clean_text(text)
    if not to or not clean or not project:
        return None
    if return_key:
        existing = msgledger.find_return(data_root, return_key)
        if existing is not None:
            return existing
    row, replay = msgledger.record(
        data_root,
        project=project,
        from_agent=msgledger.OPERATOR,
        to_agent=to,
        text=clean,
        return_key=return_key,
    )
    if not replay and row.get("delivered_via") != "program":
        try:
            typed, why = msgdeliver.try_delivery(data_root, row["id"])
        except Exception as exc:  # noqa: BLE001 — message stays queued for retry
            typed, why = False, f"{type(exc).__name__}: {exc}"
        if typed:
            msgdeliver.clear_backoff(data_root, to)
        else:
            wait_code, _ = msgdeliver.refused_when_sent(data_root, to, why)
            msgdeliver.track_waiting(data_root, {row["id"]: wait_code})
        row = msgledger.find(data_root, row["id"]) or row
    return row


def assign_role(
    view_store: Any,
    to: str,
    project: str,
    session_ref: str,
    role: str | None,
    *,
    pin_in_store: bool = False,
    issue_coordinator_grant: bool = True,
    notify_text: str | None = None,
    store: Any = None,
    send_notice: bool = True,
) -> dict[str, Any]:
    """Single source of truth for assigning/removing a chat role and notifying the chat."""
    from . import app_settings, memberships
    from .file_safety import edit_json

    root = view_store.data_root
    notice_key: list[str] = []
    assign_path = root / ASSIGNMENTS

    def change_legacy(rows):
        if role is None or role not in BUILTINS:
            rows.pop(to, None)
        else:
            binding = {"role": role, "project": project, "session_ref": session_ref}
            if notice_key or any(rows.get(to, {}).get(key) != val for key, val in binding.items()):
                key = notice_key[0] if notice_key else "role_" + uuid4().hex
                if not notice_key:
                    notice_key.append(key)
                rows[to] = {**binding, "notice": key}

    enabled = bool(app_settings.load(root)[SETTING])
    if enabled:
        from .agentops import access, permissions, roles
        from .agentops.store import Store

        def write_store(target: Any) -> None:
            if role is None:
                roles.unassign(target, to, session_ref)
            else:
                if pin_in_store or roles.current(target, to, session_ref) is not None:
                    roles.assign(target, to, session_ref, role, {}, check_expected=False)
                if need_grant and project:
                    permissions.ensure_coordinator_grant(target, project, to, session_ref)

        def apply_enabled(active_store: Any = None) -> None:
            has_store = active_store is not None or Store.exists(root)
            has_pinned = False
            if (has_store or pin_in_store) and isinstance(session_ref, str) and session_ref.strip():
                if active_store is not None:
                    pinned = roles.current(active_store, to, session_ref)
                else:
                    with Store.open(root, "operator", view_store) as reader:
                        pinned = roles.current(reader, to, session_ref)
                has_pinned = pinned is not None
                prev_id = pinned.role_id if pinned is not None else None
                if (role is None and prev_id) or (role is not None and (pin_in_store or has_pinned) and prev_id != role):
                    notice_key.append("role_" + uuid4().hex)
            if role in BUILTINS or assign_path.is_file() or not pin_in_store:
                edit_json(assign_path, change_legacy)
            if isinstance(session_ref, str) and session_ref.strip() and (pin_in_store or has_pinned or need_grant):
                if active_store is not None:
                    write_store(active_store)
                else:
                    with Store.open(root, "operator", view_store, write=True) as current:
                        write_store(current)

        member_meta = (
            access.member(view_store, to, project)
            if (role == "coordinator" and issue_coordinator_grant and project)
            else None
        )
        need_grant = bool(member_meta and member_meta.get("session_ref") == session_ref)
        if store is not None:
            apply_enabled(store)
        else:
            with memberships.locked(root):
                apply_enabled(None)
    else:
        edit_json(assign_path, change_legacy)

    if send_notice and enabled and notice_key and project:
        if role is not None:
            notify_chat(root, project, to, notify_text or ROLE_CHANGED_NOTICE, return_key=notice_key[0])
        elif notify_text:
            notify_chat(root, project, to, notify_text, return_key=notice_key[0])
    return {"to": to, "role": role, "notice": notice_key[0] if notice_key else ""}
