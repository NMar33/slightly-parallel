"""Server-side settlement of operator #team, #team-role and #team-permissions tags.

All state changes and permission grants happen strictly on the server from a
verified local capture-hook call; no LLM tool call can reach this module.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

from fastapi import HTTPException

from .. import agent_roles, chatstore, clocktime, entrypointask, file_safety, hookshared, memberships, msgdeliver, msgledger, nextlib, sessions
from . import access, connections, contract as c, delivery, graph, mode, permissions, roles, spawn
from .store import Store

TEAM_ASKS_FILE = "team_asks.json"
TEAM_COMMANDS = hookshared.TEAM_COMMANDS
parse_team_tag = hookshared.parse_team_tag

BUILTIN_ROLE_ORDER: tuple[str, ...] = (
    "coordinator",
    "worker",
    "critic",
    "task-manager",
    "bug-hunter",
    "environment-master",
    "historian",
)

ROLE_LABELS_EN: dict[str, str] = {
    "coordinator": "Coordinator",
    "worker": "Worker",
    "critic": "Critic",
    "task-manager": "Task Manager",
    "bug-hunter": "Bug Hunter",
    "environment-master": "Environment Master",
    "historian": "Historian",
}

GROUP_LABELS: dict[str, tuple[str, str, str, str]] = {
    "ru": (
        "собирать команду и запускать агентов",
        "создавать и передавать ветки и папки",
        "шаблоны ролей/связей и выдача прав",
        "будить агента вне очереди (hard)",
    ),
    "en": (
        "assemble teams and spawn agents",
        "create and transfer branches and folders",
        "role/connection templates and granting access",
        "wake agents out of turn (hard)",
    ),
}

GROUP_SHORT: dict[str, tuple[str, str, str, str]] = {
    "ru": (
        "команда и запуск",
        "ветки и папки",
        "шаблоны и выдача прав",
        "вне очереди (hard)",
    ),
    "en": (
        "team & spawn",
        "branches & folders",
        "templates & grants",
        "out-of-turn wake (hard)",
    ),
}

_PERM_PAIR_RE = re.compile(
    r"^\s*([1-4])\s*[:·=.\-]?\s*(a|b|а|б|нет|да|no|yes)\s*$",
    re.IGNORECASE,
)
_PERM_ON_TOKENS = frozenset({"b", "б", "да", "yes"})


def parse_permission_toggles(
    text: str, *, quote_spans: Sequence[tuple[int, int]] = (),
) -> dict[int, bool] | None:
    """Parse ``1 b`` or ``1 b, 3 a`` into 0-based group index -> bool, or None."""
    if not hookshared.operator_wrote(text):
        return None
    said = hookshared.command_text(text or "", quote_spans=quote_spans)
    if nextlib._COMMAND_RE.search(said):
        return None
    body = hookshared.plain_text(text or "").strip()
    if not body or "?" in body:
        return None
    parts = [part for part in re.split(r"[,;]+", body) if part.strip()]
    if not parts:
        return None
    updates: dict[int, bool] = {}
    for part in parts:
        m = _PERM_PAIR_RE.match(part)
        if m is None:
            return None
        idx = int(m.group(1)) - 1
        token = m.group(2).lower()
        updates[idx] = token in _PERM_ON_TOKENS
    return updates


def _read_menu_choice(
    text: str, offered: int, *, allow_zero: bool = False,
    quote_spans: Sequence[tuple[int, int]] = (),
) -> tuple[str, int]:
    """Reuse entrypointask.read_choice, extending single-number parsing to 0 when offered."""
    choice = entrypointask.read_choice(text, max(1, offered), quote_spans=quote_spans)
    kind = str(choice.get("kind") or "")
    if kind == "number":
        return "number", int(choice["number"])
    if kind in ("yes", "no", "command", "question"):
        return kind, 0
    if allow_zero and kind == "unclear":
        body = hookshared.plain_text(text or "").strip()
        words = [w.lower() for w in entrypointask._WORD.findall(body)]
        found = [int(m.group(1)) for m in nextlib._NUMBER_RE.finditer(body)]
        if found and set(found) == {0} and not any(w in entrypointask._NO for w in words):
            return "number", 0
    return "other", 0


def is_standalone_team_or_answer(
    text: str, pending_ask: dict[str, Any] | None = None,
    *, quote_spans: Sequence[tuple[int, int]] = (),
) -> bool:
    """True when ``text`` is solely a #team* command or a direct answer to ``pending_ask``."""
    if not hookshared.operator_wrote(text) or msgledger.MARKER_RE.match(text or ""):
        return False
    if hookshared.team_tag_only(text, quote_spans=quote_spans):
        return True
    if not isinstance(pending_ask, dict) or not pending_ask.get("kind"):
        return False
    kind = str(pending_ask.get("kind") or "")
    if kind == "permissions":
        if parse_permission_toggles(text, quote_spans=quote_spans) is not None:
            return True
        ckind, _ = _read_menu_choice(text, 4, quote_spans=quote_spans)
        return ckind == "no"
    offered = int(pending_ask.get("offered") or 2)
    allow_zero = bool(pending_ask.get("allow_zero"))
    ckind, _ = _read_menu_choice(text, offered, allow_zero=allow_zero, quote_spans=quote_spans)
    if ckind == "number":
        return True
    if ckind == "no":
        return True
    if ckind == "yes" and kind in ("enable_mode", "create_team"):
        return True
    return False


def _role_display(role_card: c.Role, lang: str) -> str:
    if lang == "en" and role_card.id in ROLE_LABELS_EN:
        return ROLE_LABELS_EN[role_card.id]
    return role_card.name


def _ordered_catalog(store: Store) -> list[c.Role]:
    by_id = {r.id: r for r in roles.catalog(store)}
    ordered = [by_id.pop(rid) for rid in BUILTIN_ROLE_ORDER if rid in by_id]
    ordered.extend(by_id[rid] for rid in sorted(by_id))
    return ordered


def _current_role_label(store: Store, project: str, agent_id: str, session_ref: str, lang: str) -> tuple[str, str]:
    visible = roles.visible(store, project, agent_id, session_ref)
    if not visible or not visible.role_id:
        return "", ("без роли" if lang == "ru" else "no role")
    card = next((r for r in roles.catalog(store) if r.id == visible.role_id), None)
    if card is None:
        return visible.role_id, visible.role_id
    return card.id, _role_display(card, lang)


def _active_actions(store: Store, project: str, agent_id: str) -> set[str]:
    now = clocktime.now()
    return {
        action
        for grant in store.all(c.Grant)
        if grant.agent_id == agent_id and access.live(store, grant, project, now)
        for action in grant.actions
    }


def _permissions_summary(actions: set[str], lang: str) -> str:
    shorts = GROUP_SHORT[lang]
    enabled = [
        shorts[idx]
        for idx, group in enumerate(c.PERMISSION_GROUPS)
        if set(group) <= actions
    ]
    if enabled:
        return ", ".join(enabled)
    if actions:
        return ", ".join(sorted(actions))
    return "нет" if lang == "ru" else "none"


def _is_perpetual_operator_grant(
    grant: c.Grant, project: str, agent_id: str, session_ref: str,
) -> bool:
    return (
        not grant.revoked_at
        and grant.agent_id == agent_id
        and grant.session_ref == session_ref
        and grant.issuer == "operator"
        and grant.parent_id is None
        and grant.participation_id is None
        and grant.expires_at is None
        and grant.scope.projects == [project]
        and grant.scope.team_ids is None
        and grant.scope.role_ids is None
        and grant.scope.models is None
        and not grant.scope.limits
    )


def _perpetual_operator_actions(
    store: Store, project: str, agent_id: str, session_ref: str,
) -> set[str]:
    now = clocktime.now()
    return {
        action
        for grant in store.all(c.Grant)
        if _is_perpetual_operator_grant(grant, project, agent_id, session_ref)
        and access.live(store, grant, project, now)
        for action in grant.actions
    }


def _agent_teams_in_project(store: Store, project: str, agent_id: str, session_ref: str) -> list[c.Team]:
    hub_ids = {seat.hub_id for seat in access.active_seats(store, agent_id, session_ref)}
    team_ids = {store.get(c.Hub, hid).team_id for hid in hub_ids}
    return [
        team for team in store.all(c.Team)
        if team.id in team_ids and access.serves(team, project)
    ]


def _offer_enable_mode(tag: dict[str, str], lang: str, turn: int, text: str) -> tuple[str, dict[str, Any]]:
    if lang == "ru":
        answer = (
            "[slightly-parallel] Командный режим выключен. Включить «Мультиагентная разработка» и продолжить?\n"
            "1 · включить командный режим и продолжить\n"
            "2 · отмена"
        )
    else:
        answer = (
            '[slightly-parallel] Team mode is off. Enable "Multi-agent development" and continue?\n'
            "1 · enable team mode and continue\n"
            "2 · cancel"
        )
    pending = {
        "kind": "enable_mode",
        "tag": tag,
        "lang": lang,
        "offered": 2,
        "allow_zero": False,
        "offered_turn": turn,
        "offered_text": text,
    }
    return answer, pending


def _status_text(view, project: str, agent_id: str, session_ref: str, lang: str) -> str:
    with Store.open(view.data_root, "operator", view) as current:
        joined = _agent_teams_in_project(current, project, agent_id, session_ref)
        _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
        perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
        active_teams = [
            team.name for team in current.all(c.Team)
            if project in team.projects and team.status == "active"
        ]
    if joined:
        names = ", ".join(f"«{t.name}»" if lang == "ru" else f'"{t.name}"' for t in joined)
        if lang == "ru":
            return (
                f"[slightly-parallel] Чат {agent_id} в проекте {project}: команды {names} · "
                f"роль: {role_label} · права: {perms}.\n"
                "Сменить роль: #team-role · настроить права: #team-permissions · другая команда: #team {имя}"
            )
        return (
            f"[slightly-parallel] Chat {agent_id} in project {project}: teams {names} · "
            f"role: {role_label} · permissions: {perms}.\n"
            "Change role: #team-role · edit permissions: #team-permissions · another team: #team {name}"
        )
    if lang == "ru":
        teams_line = (
            f"Активные команды проекта {project}: {', '.join(f'«{n}»' for n in active_teams)}."
            if active_teams else f"В проекте {project} пока нет активных команд."
        )
        return (
            f"[slightly-parallel] Чат {agent_id} не состоит ни в одной команде проекта {project} · "
            f"роль: {role_label} · права: {perms}.\n"
            f"{teams_line}\n"
            "Войти или создать команду: #team {имя} · роль: #team-role · права: #team-permissions"
        )
    teams_line = (
        f"Active teams in project {project}: {', '.join(active_teams)}."
        if active_teams else f"No active teams in project {project} yet."
    )
    return (
        f"[slightly-parallel] Chat {agent_id} is not in any team of project {project} · "
        f"role: {role_label} · permissions: {perms}.\n"
        f"{teams_line}\n"
        "Join or create a team: #team {name} · role: #team-role · permissions: #team-permissions"
    )


def _run_team_named(
    view, project: str, agent_id: str, session_ref: str, team_name: str, lang: str, turn: int, text: str,
) -> tuple[str, dict[str, Any] | None]:
    wanted = hookshared.fold_lane(team_name)
    with Store.open(view.data_root, "operator", view) as current:
        project_teams = [team for team in current.all(c.Team) if access.serves(team, project)]
        matched = next((team for team in project_teams if hookshared.fold_lane(team.name) == wanted), None)
        if matched is None:
            similar = hookshared.lane_matches(team_name, [team.name for team in project_teams])
            if lang == "ru":
                lines = [
                    f"[slightly-parallel] Команды «{team_name}» в проекте {project} нет. Создать?",
                    "1 · создать, этот чат будет координатором",
                    "2 · не создавать",
                ]
                if similar:
                    lines.append("Похожие имена: " + ", ".join(similar))
            else:
                lines = [
                    f'[slightly-parallel] Team "{team_name}" does not exist in project {project}. Create it?',
                    "1 · create, this chat will be the coordinator",
                    "2 · do not create",
                ]
                if similar:
                    lines.append("Similar names: " + ", ".join(similar))
            return "\n".join(lines), {
                "kind": "create_team",
                "team_name": team_name,
                "lang": lang,
                "offered": 2,
                "allow_zero": False,
                "offered_turn": turn,
                "offered_text": text,
            }
        in_team = any(
            team.id == matched.id
            for team in _agent_teams_in_project(current, project, agent_id, session_ref)
        )
        if in_team:
            _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
            perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
            if lang == "ru":
                return (
                    f"[slightly-parallel] Чат {agent_id} уже состоит в команде «{matched.name}» · "
                    f"роль: {role_label} · права: {perms}.\n"
                    "Сменить роль: #team-role · настроить права: #team-permissions"
                ), None
            return (
                f'[slightly-parallel] Chat {agent_id} is already in team "{matched.name}" · '
                f"role: {role_label} · permissions: {perms}.\n"
                "Change role: #team-role · edit permissions: #team-permissions"
            ), None
    if lang == "ru":
        answer = (
            f"[slightly-parallel] Добавить {agent_id} в команду «{matched.name}» как:\n"
            "1 · Исполнитель\n"
            "2 · Критик\n"
            "3 · Координатор\n"
            "0 · без роли"
        )
    else:
        answer = (
            f'[slightly-parallel] Add {agent_id} to team "{matched.name}" as:\n'
            "1 · Worker\n"
            "2 · Critic\n"
            "3 · Coordinator\n"
            "0 · without a role"
        )
    return answer, {
        "kind": "join_team",
        "team_id": matched.id,
        "team_name": matched.name,
        "lang": lang,
        "offered": 3,
        "allow_zero": True,
        "offered_turn": turn,
        "offered_text": text,
    }


def _run_role_menu(
    view, project: str, agent_id: str, session_ref: str, lang: str, turn: int, text: str,
) -> tuple[str, dict[str, Any]]:
    with Store.open(view.data_root, "operator", view) as current:
        ordered = _ordered_catalog(current)
        current_id, current_label = _current_role_label(current, project, agent_id, session_ref, lang)
    role_ids = [r.id for r in ordered]
    if lang == "ru":
        lines = [f"[slightly-parallel] Текущая роль {agent_id}: {current_label}. Выберите роль:"]
        for idx, card in enumerate(ordered, 1):
            mark = " *" if card.id == current_id else ""
            lines.append(f"{idx} · {_role_display(card, lang)}{mark}")
        lines.append("0 · снять роль")
    else:
        lines = [f"[slightly-parallel] Current role of {agent_id}: {current_label}. Choose a role:"]
        for idx, card in enumerate(ordered, 1):
            mark = " *" if card.id == current_id else ""
            lines.append(f"{idx} · {_role_display(card, lang)}{mark}")
        lines.append("0 · remove role")
    return "\n".join(lines), {
        "kind": "choose_role",
        "role_ids": role_ids,
        "lang": lang,
        "offered": len(role_ids),
        "allow_zero": True,
        "offered_turn": turn,
        "offered_text": text,
    }


def _format_permissions_lines(actions: set[str], lang: str) -> list[str]:
    labels = GROUP_LABELS[lang]
    width = max(len(lbl) for lbl in labels)
    no_word, yes_word = ("нет", "да") if lang == "ru" else ("no", "yes")
    lines: list[str] = []
    for idx, group in enumerate(c.PERMISSION_GROUPS):
        on = set(group) <= actions
        a_mark = "a" if on else "a*"
        b_mark = "b*" if on else "b"
        pad = " " * (width - len(labels[idx]))
        lines.append(f"{idx + 1} · {labels[idx]}:{pad} {a_mark} {no_word} / {b_mark} {yes_word}")
    return lines


def _run_permissions_menu(
    view, project: str, agent_id: str, session_ref: str, lang: str, turn: int, text: str,
) -> tuple[str, dict[str, Any]]:
    with Store.open(view.data_root, "operator", view) as current:
        actions = _perpetual_operator_actions(current, project, agent_id, session_ref)
    body_lines = _format_permissions_lines(actions, lang)
    if lang == "ru":
        head = f"[slightly-parallel] Бессрочные права {agent_id} в проекте {project} (* — сейчас):"
        foot = "Ответьте парой или через запятую, например: 1 b или 1 b, 3 a (нет — отмена)."
    else:
        head = f"[slightly-parallel] Perpetual permissions of {agent_id} in project {project} (* — current):"
        foot = "Reply with one or more pairs, e.g.: 1 b or 1 b, 3 a (no — cancel)."
    return "\n".join([head, *body_lines, foot]), {
        "kind": "permissions",
        "lang": lang,
        "offered": len(c.PERMISSION_GROUPS),
        "allow_zero": False,
        "offered_turn": turn,
        "offered_text": text,
    }


def _execute_tag(
    view, project: str, agent_id: str, session_ref: str, tag: dict[str, str], lang: str, turn: int, text: str,
) -> tuple[str, dict[str, Any] | None]:
    cmd = tag["cmd"]
    if cmd == "team":
        if tag.get("team_name"):
            return _run_team_named(view, project, agent_id, session_ref, tag["team_name"], lang, turn, text)
        return _status_text(view, project, agent_id, session_ref, lang), None
    if cmd == "team-role":
        return _run_role_menu(view, project, agent_id, session_ref, lang, turn, text)
    if cmd == "team-permissions":
        return _run_permissions_menu(view, project, agent_id, session_ref, lang, turn, text)
    return "", None


def _create_team_as_coordinator(
    view, project: str, agent_id: str, session_ref: str, team_name: str, lang: str,
) -> str:
    try:
        clean_name = graph.name(team_name)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Name required"
        return f"[slightly-parallel] {detail}"
    wanted = hookshared.fold_lane(clean_name)
    with Store.open(view.data_root, "operator", view) as reader:
        existing = next(
            (t for t in reader.all(c.Team) if access.serves(t, project) and hookshared.fold_lane(t.name) == wanted),
            None,
        )
        if existing is not None:
            if lang == "ru":
                return f"[slightly-parallel] Команда «{existing.name}» уже существует в проекте {project}. Отправьте #team {{{existing.name}}}, чтобы войти."
            return f'[slightly-parallel] Team "{existing.name}" already exists in project {project}. Send #team {{{existing.name}}} to join.'
    assigned_notice = ""
    with memberships.locked(view.data_root), Store.open(view.data_root, "operator", view, write=True) as current:
        existing = next(
            (t for t in current.all(c.Team) if access.serves(t, project) and hookshared.fold_lane(t.name) == wanted),
            None,
        )
        if existing is not None:
            if lang == "ru":
                return f"[slightly-parallel] Команда «{existing.name}» уже существует в проекте {project}. Отправьте #team {{{existing.name}}}, чтобы войти."
            return f'[slightly-parallel] Team "{existing.name}" already exists in project {project}. Send #team {{{existing.name}}} to join.'
        if not access.member(view, agent_id, project):
            return "[slightly-parallel] Existing project membership required"
        try:
            assigned = agent_roles.assign_role(
                view, agent_id, project, session_ref, "coordinator",
                pin_in_store=True, issue_coordinator_grant=True,
                store=current, send_notice=False,
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else "Role conflict"
            return f"[slightly-parallel] {detail}"
        assigned_notice = assigned["notice"]
        coord_card = next((r for r in roles.catalog(current) if r.id == "coordinator"), None)
        hub_label = coord_card.name if coord_card else "Coordinator"
        team = current.add(c.Team, "created", name=clean_name, projects=[project], status="active")
        hub = current.add(c.Hub, "created", team_id=team.id, name=hub_label, purpose="coordinate")
        graph.join(current, hub, project, agent_id)
        permissions.ensure_coordinator_grant(current, project, agent_id, session_ref)
        _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
        perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
    if assigned_notice:
        agent_roles.notify_chat(
            view.data_root, project, agent_id, agent_roles.ROLE_CHANGED_NOTICE, return_key=assigned_notice,
        )
    delivery.flush(view, project)
    if lang == "ru":
        return (
            f"[slightly-parallel] Создана команда «{team.name}» в проекте {project}. "
            f"Чат {agent_id} назначен координатором ({role_label}) · права: {perms}."
        )
    return (
        f'[slightly-parallel] Created team "{team.name}" in project {project}. '
        f"Chat {agent_id} is seated as coordinator ({role_label}) · permissions: {perms}."
    )


def _join_existing_team(
    view, project: str, agent_id: str, session_ref: str, team_id: str, choice_num: int, lang: str,
) -> str:
    chosen_role = {1: "worker", 2: "critic", 3: "coordinator", 0: ""}.get(choice_num, "")
    with Store.open(view.data_root, "operator", view) as reader:
        team = reader.find(c.Team, team_id)
        if team is None or not access.serves(team, project):
            if lang == "ru":
                return f"[slightly-parallel] Команда недоступна в проекте {project}."
            return f"[slightly-parallel] Team is unavailable in project {project}."
        already = any(
            t.id == team.id for t in _agent_teams_in_project(reader, project, agent_id, session_ref)
        )
        if already:
            _, role_label = _current_role_label(reader, project, agent_id, session_ref, lang)
            perms = _permissions_summary(_active_actions(reader, project, agent_id), lang)
            if lang == "ru":
                return f"[slightly-parallel] Чат {agent_id} уже состоит в команде «{team.name}» · роль: {role_label} · права: {perms}."
            return f'[slightly-parallel] Chat {agent_id} is already in team "{team.name}" · role: {role_label} · permissions: {perms}.'
        if chosen_role == "coordinator":
            coord_hubs = [
                h for h in reader.all(c.Hub)
                if h.team_id == team.id and h.purpose == "coordinate" and h.manager_id is None
            ]
            hub = coord_hubs[0] if coord_hubs else None
            if hub is not None:
                occupant = next(
                    (p for p in reader.all(c.Participation)
                     if p.hub_id == hub.id and not p.left_at and p.agent_id != agent_id),
                    None,
                )
                if occupant is not None:
                    if lang == "ru":
                        return (
                            f"[slightly-parallel] Координационный хаб команды «{team.name}» уже занят чатом "
                            f"{occupant.agent_id}. Для смены координатора нужна явная замена на странице Teams."
                        )
                    return (
                        f'[slightly-parallel] The coordinator hub of team "{team.name}" is already occupied by '
                        f"{occupant.agent_id}. Replace the coordinator explicitly on the Teams page."
                    )

    if chosen_role:
        try:
            agent_roles.assign_role(
                view, agent_id, project, session_ref, chosen_role,
                pin_in_store=True, issue_coordinator_grant=(chosen_role == "coordinator"),
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else "Role conflict"
            return f"[slightly-parallel] {detail}"

    flushed = False
    notify_roleless_join = False
    with memberships.locked(view.data_root), Store.open(view.data_root, "operator", view, write=True) as current:
        team = current.find(c.Team, team_id)
        if team is None or not access.serves(team, project):
            if lang == "ru":
                return f"[slightly-parallel] Команда недоступна в проекте {project}."
            return f"[slightly-parallel] Team is unavailable in project {project}."
        already = any(
            t.id == team.id for t in _agent_teams_in_project(current, project, agent_id, session_ref)
        )
        if already:
            _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
            perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
            if lang == "ru":
                return f"[slightly-parallel] Чат {agent_id} уже состоит в команде «{team.name}» · роль: {role_label} · права: {perms}."
            return f'[slightly-parallel] Chat {agent_id} is already in team "{team.name}" · role: {role_label} · permissions: {perms}.'
        if chosen_role == "coordinator":
            coord_hubs = [
                h for h in current.all(c.Hub)
                if h.team_id == team.id and h.purpose == "coordinate" and h.manager_id is None
            ]
            hub = coord_hubs[0] if coord_hubs else None
            if hub is not None:
                occupant = next(
                    (p for p in current.all(c.Participation)
                     if p.hub_id == hub.id and not p.left_at and p.agent_id != agent_id),
                    None,
                )
                if occupant is not None:
                    if lang == "ru":
                        return (
                            f"[slightly-parallel] Координационный хаб команды «{team.name}» уже занят чатом "
                            f"{occupant.agent_id}. Для смены координатора нужна явная замена на странице Teams."
                        )
                    return (
                        f'[slightly-parallel] The coordinator hub of team "{team.name}" is already occupied by '
                        f"{occupant.agent_id}. Replace the coordinator explicitly on the Teams page."
                    )
            if hub is None:
                coord_card = next((r for r in roles.catalog(current) if r.id == "coordinator"), None)
                hub = current.add(
                    c.Hub, "created", team_id=team.id,
                    name=coord_card.name if coord_card else "Coordinator",
                    purpose="coordinate",
                )
            graph.join(current, hub, project, agent_id)
            permissions.ensure_coordinator_grant(current, project, agent_id, session_ref)
            flushed = True
        else:
            if chosen_role:
                hub = spawn.ensure_work_hub(
                    current, team.id,
                    spawn.New(key="join", name=agent_id, role_id=chosen_role),
                )
            else:
                # 0 ("without a role"): join a compatible work hub without clearing any
                # pre-existing global role assigned to this chat.
                current_rid, _ = _current_role_label(current, project, agent_id, session_ref, lang)
                hub = next(
                    (h for h in current.all(c.Hub)
                     if h.team_id == team.id and h.purpose == "work"
                     and (not h.role_ids or (current_rid and current_rid in h.role_ids))),
                    None,
                )
                if hub is None:
                    hub = current.add(
                        c.Hub, "created", team_id=team.id, name=agent_id, purpose="work",
                        manager_id=connections.team_coordinator_hub(current, team.id),
                    )
                notify_roleless_join = True
            graph.join(current, hub, project, agent_id)
            flushed = True
        _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
        perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
        team_title = team.name
    if notify_roleless_join:
        agent_roles.notify_chat(
            view.data_root,
            project,
            agent_id,
            f'You joined team "{team_title}" in project {project}. Call ops_read {{project: "{project}"}} to inspect team state.',
        )
    if flushed:
        delivery.flush(view, project)
    if lang == "ru":
        return (
            f"[slightly-parallel] Чат {agent_id} добавлен в команду «{team_title}» · "
            f"роль: {role_label} · права: {perms}."
        )
    return (
        f'[slightly-parallel] Added {agent_id} to team "{team_title}" · '
        f"role: {role_label} · permissions: {perms}."
    )


def _apply_role_choice(
    view, project: str, agent_id: str, session_ref: str, role_ids: list[str], choice_num: int, lang: str,
) -> str:
    if choice_num == 0:
        agent_roles.assign_role(
            view, agent_id, project, session_ref, None,
            pin_in_store=True,
            notify_text="Your role assignment was removed.",
        )
        with Store.open(view.data_root, "operator", view) as current:
            perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
        if lang == "ru":
            return f"[slightly-parallel] Роль чата {agent_id} снята · права: {perms}."
        return f"[slightly-parallel] Removed role from chat {agent_id} · permissions: {perms}."
    role_id = role_ids[choice_num - 1]
    try:
        agent_roles.assign_role(
            view, agent_id, project, session_ref, role_id,
            pin_in_store=True, issue_coordinator_grant=(role_id == "coordinator"),
        )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Role conflict"
        return f"[slightly-parallel] {detail}"
    with Store.open(view.data_root, "operator", view) as current:
        _, role_label = _current_role_label(current, project, agent_id, session_ref, lang)
        perms = _permissions_summary(_active_actions(current, project, agent_id), lang)
    if lang == "ru":
        return f"[slightly-parallel] Роль чата {agent_id}: {role_label} · права: {perms}."
    return f"[slightly-parallel] Role of chat {agent_id}: {role_label} · permissions: {perms}."


def _apply_permission_toggles(
    view, project: str, agent_id: str, session_ref: str, toggles: dict[int, bool], lang: str,
) -> str:
    affected_children: list[str] = []
    with memberships.locked(view.data_root), Store.open(view.data_root, "operator", view, write=True) as current:
        now = clocktime.now()
        own_grants = [
            g for g in current.all(c.Grant)
            if _is_perpetual_operator_grant(g, project, agent_id, session_ref)
            and access.live(current, g, project, now)
        ]
        kept_actions: set[str] = {a for g in own_grants for a in g.actions}
        kept_delegable: set[str] = {a for g in own_grants for a in g.delegable}
        for idx, enabled in toggles.items():
            if 0 <= idx < len(c.PERMISSION_GROUPS):
                group = c.PERMISSION_GROUPS[idx]
                if enabled:
                    kept_actions.update(group)
                    kept_delegable.update(group)
                else:
                    kept_actions.difference_update(group)
                    kept_delegable.difference_update(group)

        action_order = (*c.COORDINATOR_ACTIONS, "redelegate", "connect")
        final_actions: list[c.Action] = [a for a in action_order if a in kept_actions]
        final_delegable: list[c.Action] = [a for a in final_actions if a in kept_delegable]

        # Track live child grants before editing so we only report children that lose validity.
        own_ids = {g.id for g in own_grants}
        live_children_before = [
            child for child in current.all(c.Grant)
            if child.parent_id in own_ids and not child.revoked_at
            and access.live(current, child, project, now)
        ]

        if final_actions:
            # Prefer editing an existing perpetual operator grant in place (especially one
            # with delegated children) so its ID stays stable and covered child grants stay live.
            primary = next(
                (g for g in own_grants if any(ch.parent_id == g.id for ch in live_children_before)),
                own_grants[0] if own_grants else None,
            )
            if primary is not None:
                if list(primary.actions) != final_actions or list(primary.delegable) != final_delegable:
                    current.edit(primary, "updated", actions=final_actions, delegable=final_delegable)
                for extra in own_grants:
                    if extra.id != primary.id and not any(ch.parent_id == extra.id for ch in live_children_before):
                        current.edit(extra, "superseded", revoked_at=now)
            else:
                permissions.issue(
                    current, project, agent_id, session_ref,
                    {
                        "actions": final_actions,
                        "delegable": final_delegable,
                        "scope": {"projects": [project]},
                    },
                )
        else:
            for g in own_grants:
                current.edit(g, "revoked", revoked_at=now)

        affected_children = sorted(
            child.id for child in live_children_before
            if not access.live(current, current.get(c.Grant, child.id), project, now)
        )
        after_operator = _perpetual_operator_actions(current, project, agent_id, session_ref)
        en_summary = _permissions_summary(_active_actions(current, project, agent_id), "en")

    agent_roles.notify_chat(
        view.data_root,
        project,
        agent_id,
        f'Your permissions in project {project} were updated ({en_summary}). Call ops_read {{project: "{project}"}} to inspect active grants.',
    )
    lines = _format_permissions_lines(after_operator, lang)
    summary = _permissions_summary(after_operator, lang)
    if lang == "ru":
        head = f"[slightly-parallel] Обновлены права {agent_id} в проекте {project} ({summary}):"
        if affected_children:
            lines.append("Делегированные гранты стали неактивны: " + ", ".join(affected_children))
    else:
        head = f"[slightly-parallel] Updated permissions of {agent_id} in project {project} ({summary}):"
        if affected_children:
            lines.append("Delegated child grants no longer active: " + ", ".join(affected_children))
    return "\n".join([head, *lines])


def _cancelled_text(lang: str) -> str:
    return "[slightly-parallel] Отменено." if lang == "ru" else "[slightly-parallel] Cancelled."


def _state_path(root):
    folder = root / "agentops"
    folder.mkdir(exist_ok=True)
    return folder / TEAM_ASKS_FILE


def _is_immediate_operator_turn(
    view, project: str, agent_id: str, offered_turn: int, offered_text: str, turn: int, text: str,
) -> bool:
    """True when no other operator turn occurred between ``offered_turn`` and ``turn``.

    Intervening non-operator turns (such as ``<sp-message>`` deliveries from
    teammates) do not cancel an open operator question.
    """
    if turn == offered_turn + 1 or (turn == offered_turn and text != offered_text):
        return True
    if turn <= offered_turn:
        return False
    chat_file = chatstore.folder(view.data_root, project, agent_id) / "chat.md"
    if not chat_file.is_file():
        return False
    try:
        recorded = sessions.parse_turns(chat_file)
    except OSError:
        return False
    intervening = [t for t in recorded if offered_turn < t.number < turn]
    return bool(intervening) and all(not nextlib._said(t) for t in intervening)


def _answer_pending(
    view, project: str, agent_id: str, session_ref: str, pending: dict[str, Any],
    turn: int, text: str, quote_spans: Sequence[tuple[int, int]],
) -> tuple[str, dict[str, Any] | None]:
    """Consume an open question on the operator's immediate next turn.

    Returns ``(answer, next_pending)``. If ``answer`` is ``""``, the operator moved
    on with an unrelated message and the open question was silently cancelled.
    """
    offered_turn = int(pending.get("offered_turn") or 0)
    offered_text = str(pending.get("offered_text") or "")
    if not _is_immediate_operator_turn(view, project, agent_id, offered_turn, offered_text, turn, text):
        return "", None

    lang = str(pending.get("lang") or entrypointask.lang_of(view, text))
    kind = str(pending.get("kind") or "")

    if kind == "permissions":
        toggles = parse_permission_toggles(text, quote_spans=quote_spans)
        if toggles is not None:
            return _apply_permission_toggles(view, project, agent_id, session_ref, toggles, lang), None
        ckind, _ = _read_menu_choice(text, 4, quote_spans=quote_spans)
        if ckind == "no":
            return _cancelled_text(lang), None
        return "", None

    offered = int(pending.get("offered") or 2)
    allow_zero = bool(pending.get("allow_zero"))
    ckind, num = _read_menu_choice(text, offered, allow_zero=allow_zero, quote_spans=quote_spans)

    if kind == "enable_mode":
        if (ckind == "number" and num == 1) or ckind == "yes":
            mode.enable(view.data_root, view)
            saved_tag = pending.get("tag")
            if isinstance(saved_tag, dict) and saved_tag.get("cmd") in TEAM_COMMANDS:
                ans, next_pending = _execute_tag(
                    view, project, agent_id, session_ref, saved_tag, lang, turn, text,
                )
                prefix = (
                    "[slightly-parallel] Командный режим включён.\n"
                    if lang == "ru"
                    else "[slightly-parallel] Team mode enabled.\n"
                )
                clean_ans = ans.removeprefix("[slightly-parallel] ")
                return prefix + clean_ans, next_pending
            return (
                "[slightly-parallel] Командный режим включён."
                if lang == "ru"
                else "[slightly-parallel] Team mode enabled."
            ), None
        if (ckind == "number" and num == 2) or ckind == "no":
            return _cancelled_text(lang), None
        return "", None

    if kind == "create_team":
        if (ckind == "number" and num == 1) or ckind == "yes":
            return _create_team_as_coordinator(
                view, project, agent_id, session_ref, str(pending.get("team_name") or ""), lang,
            ), None
        if (ckind == "number" and num == 2) or ckind == "no":
            return _cancelled_text(lang), None
        return "", None

    if kind == "join_team":
        if ckind == "number" and num in (0, 1, 2, 3):
            return _join_existing_team(
                view, project, agent_id, session_ref, str(pending.get("team_id") or ""), num, lang,
            ), None
        if ckind == "no":
            return _cancelled_text(lang), None
        return "", None

    if kind == "choose_role":
        raw_roles = pending.get("role_ids")
        role_ids = [str(r) for r in raw_roles if isinstance(r, str)] if isinstance(raw_roles, list) else []
        if ckind == "number" and 0 <= num <= len(role_ids):
            return _apply_role_choice(view, project, agent_id, session_ref, role_ids, num, lang), None
        if ckind == "no":
            return _cancelled_text(lang), None
        return "", None

    return "", None


def handle_capture_tag(
    view,
    *,
    project: str,
    agent_id: str,
    session_ref: str,
    turn: int,
    text: str,
    quote_spans: Sequence[tuple[int, int]] = (),
) -> dict[str, Any]:
    """Process a local hook notification for ``#team*`` or an open team question."""
    root = view.data_root
    if not hookshared.operator_wrote(text) or msgledger.MARKER_RE.match(text or ""):
        return {"handled": False, "answer": "", "pending": None}
    meta = msgdeliver.chat_meta(root, agent_id)
    if not meta or meta.get("helper") or meta.get("agent_id") != agent_id:
        return {"handled": False, "answer": "", "pending": None}
    effective_session = str(meta.get("session_ref") or session_ref or "").strip()
    if not effective_session or (session_ref and effective_session != session_ref):
        return {"handled": False, "answer": "", "pending": None}
    member_meta = access.member(view, agent_id, project)
    if not member_meta:
        return {"handled": False, "answer": "", "pending": None}

    key = f"{project}:{agent_id}"
    state_file = _state_path(root)
    lock_file = state_file.with_name(TEAM_ASKS_FILE + ".lock")
    with file_safety.acquire_flock(lock_file, mode="a"):
        try:
            state = file_safety.safe_read_json(state_file)
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        raw_entry = state.get(key)
        entry: dict[str, Any] = dict(raw_entry) if isinstance(raw_entry, dict) else {}
        if entry.get("session_ref") != effective_session:
            entry = {"session_ref": effective_session}

        def _public(item: Any) -> dict[str, Any] | None:
            if not isinstance(item, dict) or not item.get("kind"):
                return None
            return {
                "kind": item["kind"],
                "offered": item.get("offered", 2),
                "allow_zero": bool(item.get("allow_zero")),
                "turn": item.get("offered_turn"),
            }

        last = entry.get("last")
        if (
            isinstance(last, dict)
            and last.get("turn") == turn
            and last.get("text") == text
        ):
            return {
                "handled": bool(last.get("handled")),
                "answer": str(last.get("answer") or ""),
                "pending": _public(entry.get("pending")),
            }

        tag = parse_team_tag(text, quote_spans=quote_spans)
        pending = entry.get("pending") if isinstance(entry.get("pending"), dict) else None
        answer = ""
        next_pending: dict[str, Any] | None = None

        if tag is not None:
            lang = entrypointask.lang_of(view, text)
            if not mode.team_enabled(root):
                answer, next_pending = _offer_enable_mode(tag, lang, turn, text)
            else:
                answer, next_pending = _execute_tag(
                    view, project, agent_id, effective_session, tag, lang, turn, text,
                )
        elif pending is not None:
            answer, next_pending = _answer_pending(
                view, project, agent_id, effective_session, pending, turn, text, quote_spans,
            )

        handled = bool(answer)
        public_pending = _public(next_pending)
        entry["pending"] = next_pending
        entry["last"] = {
            "turn": turn,
            "text": text,
            "handled": handled,
            "answer": answer,
        }
        state[key] = entry
        file_safety.atomic_write_json(state_file, state)
        return {
            "handled": handled,
            "answer": answer,
            "pending": public_pending,
        }
