"""Manual time tracking — start / pause / resume / stop.

The generic entity routes already provide listing, hand-written entries,
and after-the-fact edits (``/api/time-entries``). What needs its own
endpoints is the *clock*: elapsed time must be computed from server
timestamps, never from a browser's clock, and a running timer must be a
durable row rather than UI state — so closing the tab, reloading, or
restarting the server never loses time.

Shape of an entry:

- running  → ``started_at`` set, ``ended_at`` empty, ``paused_at`` empty
- paused   → ``paused_at`` set (accumulating into ``paused_total_sec``)
- done     → ``ended_at`` set, ``duration_min`` frozen

``share_pct`` is the multiplier for working several projects at once:
attributed minutes = elapsed × share ÷ 100. Changing the share closes the
current entry and opens a fresh one, so every entry keeps one honest rate.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import Field

from ..date_utils import today_yymm_dd
from ..db import ViewStore
from .. import sport, timeauto, timebreak, timehealth, timereminders
from .deps import create_answer, etag_for, get_store, json_response, maybe_304
from .lenses import create_entity

router = APIRouter()

# A time entry's clock — load, write a change, resume, delete — lives in
# timelib.py: the smart timer (timeauto) changes entries too, without a router.
from ..timelib import (  # noqa: E402,F401
    ENT, RUNAWAY_HOURS, _int, _load, _now, _parse, _patch, decorate, elapsed_seconds, time_resume_row,
)
from ..timelib import _delete  # noqa: E402,F401


@router.post("/api/time/start", status_code=201)
def time_start(
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Open a running entry. Several can run at once — one per block
    (sprint, or the no-sprint bucket) — because working two blocks in
    parallel is exactly what the share multiplier is for. The same block
    cannot be punched twice."""
    project = str(body.get("project") or "").strip()
    if not project:
        raise HTTPException(status_code=422, detail="project is required")

    sprint_key = str(body.get("sprint_id") or "").strip()
    open_rows = store.query(
        f"SELECT * FROM {ENT.view} WHERE project = ? "
        "AND (ended_at IS NULL OR ended_at = '') "
        # The auto-timer's own rows never block a timer you start.
        "AND COALESCE(CAST(source AS VARCHAR), '') <> 'auto' "
        "AND COALESCE(CAST(sprint_id AS VARCHAR), '') = ?",
        (project, sprint_key),
    )
    if open_rows:
        raise HTTPException(
            status_code=409,
            detail=(
                "a timer is already running for this block — stop it first "
                f"({open_rows[0].get('id')})"
            ),
        )

    now = _now()
    # Absent is the whole of it; a value given must be one: 0 or "abc"
    # used to start the timer at 100 % without a word.
    given = body.get("share_pct")
    share = 100 if given in (None, "") else _int(given)
    if not 1 <= share <= 100:
        raise HTTPException(status_code=422, detail="share_pct must be 1-100")

    payload = {
        "created_date": today_yymm_dd(),
        "created_time": now.strftime("%H:%M"),
        "project": project,
        "agent_id": str(body.get("actor") or "operator"),
        "started_at": now.isoformat(),
        "ended_at": "",
        "paused_at": "",
        "paused_total_sec": 0,
        "duration_min": 0,
        "share_pct": share,
        "goal_id": str(body.get("goal_id") or ""),
        "sprint_id": str(body.get("sprint_id") or ""),
        "note": str(body.get("note") or ""),
        "task_id": str(body.get("task_id") or ""),
    }
    created = create_entity(store, ENT, payload)
    return create_answer(decorate(created["metadata"]),
                         existing=bool(created.get("existing")),
                         warnings=created.get("warnings"))


@router.post("/api/time/{entry_id}/pause")
def time_pause(
    entry_id: str, store: ViewStore = Depends(get_store)
) -> dict:
    """Hold the clock without closing the entry."""
    _load(store, entry_id)

    def pause(r: dict) -> dict:
        if str(r.get("ended_at") or ""):
            raise HTTPException(status_code=409, detail="entry is already stopped")
        if str(r.get("paused_at") or ""):
            return {}  # already paused — idempotent
        return {"paused_at": _now().isoformat()}

    return _patch(store, entry_id, pause)


@router.post("/api/time/{entry_id}/resume")
def time_resume(
    entry_id: str, store: ViewStore = Depends(get_store)
) -> dict:
    """Bank the paused stretch and start counting again."""
    row = _load(store, entry_id)
    return time_resume_row(store, row, _now(), refuse_stopped=True)


@router.post("/api/time/{entry_id}/stop")
def time_stop(
    entry_id: str,
    body: dict = Body(default={}),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Close the entry and freeze its duration."""
    _load(store, entry_id)
    now = _now()

    def stop(r: dict) -> dict:
        if str(r.get("ended_at") or ""):
            raise HTTPException(status_code=409, detail="entry is already stopped")
        # A pause that was never resumed still counts as paused time.
        paused_at = _parse(str(r.get("paused_at") or ""))
        banked = _int(r.get("paused_total_sec"))
        if paused_at is not None:
            banked += max(0, int((now - paused_at).total_seconds()))
        updates = {
            "ended_at": now.isoformat(),
            "paused_at": "",
            "paused_total_sec": str(banked),
        }
        secs = elapsed_seconds({**r, **updates}, now)
        updates["duration_min"] = str(max(0, round(secs / 60)))
        note = body.get("note")
        if note is not None:
            updates["note"] = str(note)
        return updates

    return _patch(store, entry_id, stop)


def _minute() -> int:
    """Part of the ETag of an answer that holds elapsed time: a running
    timer moves it with no write, and a stamp kept by the files alone
    answered the minute poll with 304 and the old total."""
    return int(time.time() // 60)


@router.get("/api/time/running")
def time_running(
    request: Request, store: ViewStore = Depends(get_store)
) -> Response:
    """Every open timer, across all projects — the global "still ticking" view."""
    etag = etag_for(f"time:running:{_minute()}", store)
    if (r := maybe_304(request, etag)) is not None:
        return r
    rows = store.query(
        f"SELECT * FROM {ENT.view} WHERE ended_at IS NULL OR ended_at = '' "
        "ORDER BY started_at ASC"
    )
    now = _now()
    return json_response(
        {"total": len(rows), "running": [decorate(r, now) for r in rows]}, etag
    )


def _minutes_summing_to(secs: dict[str, int], total_sec: int) -> dict[str, int]:
    """Whole minutes per key that add up to the rounded total exactly:
    each key's floor, then the leftover minutes to the largest remainders."""
    whole = {k: v // 60 for k, v in secs.items()}
    left = round(total_sec / 60) - sum(whole.values())
    for k in sorted(secs, key=lambda k: (-(secs[k] % 60), k))[:max(0, left)]:
        whole[k] += 1
    return whole


def _per_project_min(today: dict[str, int], week: dict[str, int], today_sec: int, week_sec: int) -> dict[str, dict[str, int]]:
    """Today and the week in minutes per project with time in the week;
    the projects add up to ``today_min`` and ``week_min``."""
    t = _minutes_summing_to(today, today_sec)
    w = _minutes_summing_to(week, week_sec)
    return {k: {"today": t.get(k, 0), "week": w[k]} for k in week if week[k] > 0}


@router.get("/api/time/summary")
def time_summary(
    request: Request,
    project: str = "",
    task_id: str = "",
    agent_work: bool = False,
    store: ViewStore = Depends(get_store),
) -> Response:
    """Attributed minutes for today, the last 7 days, per goal and per
    project — of a project, of one task (``task_id``), or of everything.
    ``per_project_min`` is what the terminal window's time card lists: the
    minute poll of the total carries it, no second read."""
    etag = etag_for(f"time:summary:{project}:{task_id}:{agent_work}:{_minute()}", store)
    if (r := maybe_304(request, etag)) is not None:
        return r

    where, params = [], []
    if project:
        where.append("project = ?")
        params.append(project)
    if task_id:
        where.append("CAST(task_id AS VARCHAR) = ?")
        params.append(task_id)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    rows = store.query(f"SELECT * FROM {ENT.view} {clause}", tuple(params))

    now = _now()
    today = today_yymm_dd()
    per_goal: dict[str, int] = {}
    per_project_today: dict[str, int] = {}
    per_project_week: dict[str, int] = {}
    today_sec = week_sec = total_sec = 0
    for row in rows:
        d = decorate(row, now)
        attributed = int(d["attributed_sec"])
        total_sec += attributed
        # One rule for the totals and the projects: today is the row's
        # created_date, the week is the last 7 days by started_at, and
        # today is always part of the week (a row whose started_at does
        # not parse still counts there).
        started = _parse(str(row.get("started_at") or ""))
        in_today = str(row.get("created_date") or "") == today
        in_week = in_today or bool(started and (now - started).days < 7)
        code = str(row.get("project") or "")
        if in_today:
            today_sec += attributed
            per_project_today[code] = per_project_today.get(code, 0) + attributed
        if in_week:
            week_sec += attributed
            per_project_week[code] = per_project_week.get(code, 0) + attributed
        gid = str(row.get("goal_id") or "")
        if gid:
            per_goal[gid] = per_goal.get(gid, 0) + attributed

    agent_minutes = {}
    if agent_work and not task_id:
        agent_where = "created_date = ?"
        agent_params = [today]
        if project:
            agent_where += " AND project = ?"
            agent_params.append(project)
        agent_rows = store.query(f"SELECT COALESCE(SUM(agent_min), 0) AS minutes FROM sessions WHERE {agent_where}", tuple(agent_params))
        agent_minutes["today_agent_min"] = round(float(agent_rows[0]["minutes"]))

    return json_response(
        {
            "project": project,
            "task_id": task_id,
            "today_min": round(today_sec / 60),
            "week_min": round(week_sec / 60),
            "total_min": round(total_sec / 60),
            "per_goal_min": {k: round(v / 60) for k, v in per_goal.items()},
            "per_project_min": _per_project_min(per_project_today, per_project_week, today_sec, week_sec),
            **agent_minutes,
        },
        etag,
    )


@router.post("/api/time/{entry_id}/delete", status_code=200)
def time_delete(
    entry_id: str, store: ViewStore = Depends(get_store)
) -> dict:
    """Remove an entry outright — mistyped, duplicated, or never worked."""
    _delete(store, entry_id)
    return {"deleted": entry_id}


# ---------------------------------------------------------------------------
# The smart timer (timeauto.py): away, working, and each project's mode
# ---------------------------------------------------------------------------


@router.get("/api/time/auto")
def time_auto(request: Request) -> dict:
    """What the smart timer sees: idle time and where it is read from, each
    project's mode, the auto spans running now, and the away notices."""
    return timeauto.of(request.app).status()


@router.post("/api/time/auto/beat")
def time_auto_beat(request: Request, body: dict = Body(...)) -> dict:
    """A page says: someone is working on this project (and this task) now.
    ``source`` names the page: ``page`` (the app's pages, the default) or
    ``window`` (the terminal window, /term: the tab in front, with input).
    Both count the same way: a beat, then the grace."""
    project = str(body.get("project") or "").strip()
    if not project:
        raise HTTPException(status_code=422, detail="project is required")
    source = str(body.get("source") or "page")
    if source not in timeauto.PAGE_SOURCES:
        raise HTTPException(status_code=422, detail=f"source must be one of {', '.join(timeauto.PAGE_SOURCES)}")
    timeauto.of(request.app).beat(project, str(body.get("task_id") or ""), source)
    return {"ok": True}


@router.post("/api/time/auto/mode")
def time_auto_mode(request: Request, body: dict = Body(...)) -> dict:
    """A project's timer: remind, auto or manual."""
    project = str(body.get("project") or "").strip()
    if not project:
        raise HTTPException(status_code=422, detail="project is required")
    timer = timeauto.of(request.app)
    timer.set_mode(project, str(body.get("mode") or ""))
    return {"project": project, "mode": timer.mode_of(project)}


@router.post("/api/time/auto/away/{entry_id}")
def time_auto_away(
    entry_id: str,
    request: Request,
    body: dict = Body(default={}),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Answer an away notice. ``count``: the away stretch counts after all
    (taken back out of the entry's paused time); ``resume``: a long absence
    goes on from now; ``stop``: it ends where you left; ``dismiss``: as is."""
    action = str(body.get("action") or "dismiss")
    note = timeauto.of(request.app).dismiss(entry_id)
    if note is None:
        raise HTTPException(status_code=404, detail="no away notice for this entry")
    row = _load(store, entry_id)
    if action == "count":
        if note.get("long"):
            row = time_resume_row(store, row, _now())
        away_sec = _int(note.get("sec"))
        return _patch(store, entry_id, lambda r: {
            "paused_total_sec": str(max(0, _int(r.get("paused_total_sec")) - away_sec)),
        })
    if action == "resume":
        return time_resume_row(store, row, _now())
    if action == "stop" and not str(row.get("ended_at") or ""):
        # Ends where you left: the pause up to now is not work.
        return time_stop(entry_id, {}, store)
    return decorate(row)


# ---------------------------------------------------------------------------
# A break the operator takes (timebreak.py, tk_810245f2 · tk_caf2b06a)
# ---------------------------------------------------------------------------


@router.get("/api/time/auto/break")
def time_auto_break_status(request: Request) -> dict:
    """Whether a break is under way (``on``, ``since``, ``sec``, what it
    paused) and today's breaks with their notes."""
    return timebreak.status(timeauto.of(request.app))


@router.post("/api/time/auto/break")
def time_auto_break(request: Request, body: dict = Body(...)) -> dict:
    """``{on: true, project?, note?}`` starts a break: the smart timer's
    auto spans close and count nothing until it ends, every running manual
    timer pauses. ``{on: false, note?}`` ends it: the timers it paused
    resume (only those still paused from it), the note stays with the
    break. Either again changes nothing."""
    on = body.get("on")
    if not isinstance(on, bool):
        raise HTTPException(status_code=422, detail="on must be true or false")
    project = body.get("project") or ""
    note = body.get("note") or ""
    if not isinstance(project, str) or not isinstance(note, str):
        raise HTTPException(status_code=422, detail="project and note must be text")
    timer = timeauto.of(request.app)
    if on:
        return timebreak.start(timer, project.strip(), note.strip())
    return timebreak.finish(timer, note.strip())


# ---------------------------------------------------------------------------
# The title row's timer and alarm (timereminders.py, tk_79327ab4)
# ---------------------------------------------------------------------------


@router.get("/api/time/reminders")
def time_reminders(request: Request) -> dict:
    """The title row's timer (``end`` in ms or null, ``min``, ``label``) and
    alarm (``at`` HH:MM, ``on``, ``next`` in ms, ``label``)."""
    return timereminders.read(timeauto.of(request.app))


@router.post("/api/time/reminders")
def time_reminders_change(request: Request, body: dict = Body(...)) -> dict:
    """A partial change of ``timer`` and ``alarm``, applied only while
    ``seen`` (the timer's ``end``, the alarm's ``next`` the window saw) is
    still so; ``applied`` says whether it was. A wrong value is refused
    whole (422)."""
    try:
        return timereminders.change(timeauto.of(request.app), body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/time/sport")
def sport_summary(
    request: Request,
    day: Annotated[str, Field(json_schema_extra={"format": "date"})] | None = None,
    progress: bool = False,
) -> dict:
    parsed: date | None = None
    if day is not None:
        try:
            parsed = date.fromisoformat(day)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD") from exc
        if parsed.isoformat() != day:
            raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD")
    return sport.summary(timeauto.of(request.app), parsed, progress)


@router.post("/api/time/sport/exercises", status_code=201)
def sport_add_exercise(request: Request, body: sport.ExerciseInput) -> sport.Exercise:
    with sport.edit(timeauto.of(request.app)) as data:
        return sport.define(data, body)


@router.post("/api/time/sport/exercises/{exercise_id}")
def sport_edit_exercise(request: Request, exercise_id: str, body: sport.Definition) -> sport.Exercise:
    with sport.edit(timeauto.of(request.app)) as data:
        try:
            return sport.define(data, body, exercise_id)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post("/api/time/sport/settings")
def sport_settings(request: Request, body: sport.Settings) -> sport.Settings:
    with sport.edit(timeauto.of(request.app)) as data:
        data.settings = data.settings.model_copy(update=body.model_dump(exclude_unset=True))
        return data.settings


@router.post("/api/time/sport/entries", status_code=201)
def sport_record(request: Request, body: sport.LogInput) -> sport.Entry:
    with sport.edit(timeauto.of(request.app)) as data:
        try:
            return sport.record(data, body)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.delete("/api/time/sport/entries/{entry_id}")
def sport_delete(request: Request, entry_id: str) -> dict:
    with sport.edit(timeauto.of(request.app)) as data:
        data.entries = [e for e in data.entries if e.id != entry_id]
    return {"deleted": entry_id}


@router.get("/api/time/health-days")
def time_health_days(request: Request, days: int = Query(default=28, ge=1, le=366)) -> dict:
    """The latest recorded local calendar days, oldest first."""
    return timehealth.read(timeauto.of(request.app), days)


@router.post("/api/time/health-days")
def time_health_record(request: Request, body: dict = Body(...)) -> dict:
    """Merge monotonically increasing counters from one terminal window."""
    try:
        return timehealth.record(timeauto.of(request.app), body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
