"""The module routers' built routes are shared from the second app of a process on, and change nothing.

An app takes them already built (route_table.py); the same app with FastAPI's
own building, the path taken on a FastAPI version nobody read, is what every
answer here is compared with.

Each test begins as if the process had made its first app already, the one
that is left alone: "first" and "second" here are the first two after it. The
tests of that very first app say so.
"""

from __future__ import annotations

import builtins
import dataclasses
import enum
import functools
import gc
import importlib
import importlib.util
import json
import logging
import re
import shutil
import threading
import time
import types
import urllib.request
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Literal, NamedTuple, Optional

import annotated_types
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, routing
from fastapi._compat import ModelField
from fastapi.datastructures import DefaultPlaceholder
from fastapi.dependencies import utils as dependencies_utils
from fastapi.dependencies.models import Dependant
from fastapi.responses import PlainTextResponse
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter
from pydantic.fields import FieldInfo
from starlette.convertors import Convertor
from typing_extensions import TypeAliasType

from backend import route_table, server
from backend.db import ViewStore
from backend.routers import deps, prefs, terminal
from backend.server import create_app
from backend.terminal_hub import TerminalHub
from tests.test_backup_under_load import Server


@pytest.fixture(autouse=True)
def _a_first_app_was_made(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_table, "_seen_first_app", True)


def _next_app_is_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_table, "_seen_first_app", False)


def _app(root: Path) -> FastAPI:
    return create_app(data_root=root, watch=False, run_monitor=False)


def _app_built_by_fastapi(root: Path) -> FastAPI:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(route_table, "KNOWN_FASTAPI", frozenset())
        return _app(root)


@pytest.fixture()
def second_root(data_root: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(data_root, tmp_path / "second-root"))


class Build(NamedTuple):
    module: str
    path: str
    plain: bool  # an APIRoute itself, not a class of its own


@pytest.fixture()
def built(monkeypatch: pytest.MonkeyPatch) -> list[Build]:
    """Every route FastAPI builds, as it builds it."""
    seen: list[Build] = []
    build = routing._populate_api_route_state

    def counted(route: Any, path: str, endpoint: Any, **kwargs: Any) -> None:
        original = getattr(route, "original_route", route)
        seen.append(Build(endpoint.__module__, path, type(original) is routing.APIRoute))
        build(route, path, endpoint, **kwargs)

    monkeypatch.setattr(routing, "_populate_api_route_state", counted)
    # Counting changes nothing: to the server it is FastAPI's own function.
    known = route_table._private()
    monkeypatch.setattr(route_table, "_PRIVATE", known._replace(functions=tuple(
        (held, name, counted if function is build else function) for held, name, function in known.functions)))
    return seen


def _of_module_routers(built: list[Build]) -> list[str]:
    """What may be shared: not the terminal's router and the page's routes, made for each app, nor a route class of its own."""
    return [build.path for build in built if build.module not in (terminal.__name__, server.__name__) and build.plain]


def _routes(app: FastAPI) -> list[Any]:
    return list(routing.iter_route_contexts(app.router.routes))


def _module_rows(app: FastAPI) -> list[Any]:
    """The included routers but the terminal's; one may be empty or begin with anything."""
    rows: list[Any] = [row for row in app.router.routes if isinstance(row, routing._IncludedRouter)]
    return [row for row in rows if not any(
        getattr(getattr(route, "endpoint", None), "__module__", None) == terminal.__name__
        for route in row.original_router.routes)]


def _module_routes(app: FastAPI) -> list[Any]:
    """The routes of the module routers that apps take already built."""
    return [context for row in _module_rows(app) for context in row.effective_route_contexts()
            if route_table._shareable(context.original_route)]


def _forget_builds(app: FastAPI) -> None:
    """As when nothing is kept yet: the next app builds cold."""
    for row in _module_rows(app):
        for kept in vars(row.original_router).get(route_table._KEPT, {}).values():
            kept._built.clear()


def _kept(router: APIRouter) -> list[Any]:
    return [entry for kept in vars(router).get(route_table._KEPT, {}).values() for entry in kept._built.values()]


# What the code copies for each app, and two apps must never share.
OWN_TO_EACH = (Dependant, dict, list, set)


def _may_be_shared(value: Any) -> bool:
    """By what a thing is, not by name: a new kind of annotation or dependency in a route is no leak."""
    if isinstance(value, OWN_TO_EACH):
        return False
    return (
        # Python's values without state, and what a program defines once: functions, classes, dependency objects.
        isinstance(value, (type(None), bool, int, float, str, bytes, tuple, frozenset, re.Pattern, enum.Enum))
        or callable(value)
        # Forms of annotation, and FastAPI's frozen Depends(...).
        or type(value).__module__ in ("typing", "types", "typing_extensions")
        or (dataclasses.is_dataclass(value) and type(value).__dataclass_params__.frozen)  # type: ignore[attr-defined]
        # Starlette's one object for a kind of path parameter; FastAPI's constants, compared by identity;
        # and what the build costs, only read once built: test_nothing_that_is_kept_changes holds that.
        or isinstance(value, (Convertor, DefaultPlaceholder, ModelField))
    )


def _parts(*start: Any) -> dict[int, Any]:
    """Every object of a built route, down through its containers and dependants."""
    found: dict[int, Any] = {}
    todo = list(start)
    while todo:
        value = todo.pop()
        if id(value) in found:
            continue
        found[id(value)] = value
        if isinstance(value, dict):
            todo += [*value.keys(), *value.values()]
        elif isinstance(value, (list, tuple, set, frozenset)):
            todo += value
        elif isinstance(value, (Dependant, routing._EffectiveRouteContext)):
            todo += [getattr(value, field.name) for field in dataclasses.fields(value)]
    return found


def _print_of(value: Any) -> Any:
    """What a kept build is, node by node, into the fields and adapters that apps share with it."""
    if type(value).__module__ in ("typing", "types") and not isinstance(value, (types.FunctionType, types.MethodType)):
        return repr(value)  # FastAPI writes an equal annotation to an endpoint's Query(...) at its own builds
    if isinstance(value, dict):
        return id(value), [(key, _print_of(item)) for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return id(value), [_print_of(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return id(value), sorted(map(id, value))
    opened = (routing._EffectiveRouteContext, Dependant, ModelField, FieldInfo, TypeAdapter, DefaultPlaceholder,
              annotated_types.BaseMetadata)
    if not isinstance(value, opened):
        return id(value)
    slots = [name for kind in type(value).__mro__ for name in getattr(kind, "__slots__", ()) if hasattr(value, name)]
    held = {name: getattr(value, name) for name in (*slots, *getattr(value, "__dict__", ()))}
    schema = held.pop("core_schema", None)
    return id(value), id(schema), repr(schema), [(name, _print_of(item)) for name, item in held.items()]


@contextmanager
def _kept_untouched(*routers: APIRouter) -> Iterator[None]:
    """Whatever happens inside, what is kept for these routers stays as it was."""
    builds = [built for router in routers for _ref, _state, built in _kept(router)]
    assert builds
    before = [_print_of(built) for built in builds]
    yield
    assert [_print_of(built) for built in builds] == before


# Made for each app: nothing to compare.
OWN_TO_THE_APP = {"original_route", "starlette_route", "app", "dependency_overrides_provider"}


def _shape(value: Any) -> Any:
    """What two builds of one thing have in common: no address, no object of the build itself."""
    if isinstance(value, types.FunctionType):
        # Made again for each app (the terminal's, the page's, FastAPI's own): the same code, another function.
        per_app = value.__module__ in (terminal.__name__, server.__name__, "fastapi.applications")
        return value.__code__ if per_app else value
    if isinstance(value, DefaultPlaceholder):
        return "default", _shape(value.value)
    if isinstance(value, Dependant) or type(value).__name__ == "ModelField":
        return tuple((field.name, _shape(getattr(value, field.name))) for field in dataclasses.fields(value))
    if type(value).__name__ in ("FieldInfo", "Body", "Query", "Path", "Header", "File", "Form"):
        return repr(value)
    if isinstance(value, dict):
        return [(key, _shape(item)) for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return [_shape(item) for item in value]
    return value


def _table(app: FastAPI) -> list[tuple[Any, ...]]:
    """Every route in the order it is tried, with all that decides its answer, in OpenAPI or not."""
    rows = []
    for context in _routes(app):
        built = context._effective_route
        route: Any = getattr(built, "starlette_route", None) or built  # a websocket's is Starlette's
        names = [field.name for field in dataclasses.fields(routing._EffectiveRouteContext)
                 if field.name not in OWN_TO_THE_APP]
        assert {"strict_content_type", "response_model_exclude_none", "is_sse_stream", "is_json_stream"} <= set(names)
        rows.append((type(context.original_route), *((name, _shape(getattr(route, name, None))) for name in names)))
    return rows


def _reached(start: Iterable[Any]) -> list[Any]:
    return _walk(start)[0]


def _walk(start: Iterable[Any], depth: int = 12) -> tuple[list[Any], set[int]]:
    """The apps, stores and terminal hubs that ``start`` leads to, through any
    object: slots, closures, partials; and the ids of all it passed. Not through
    a module, a class, a function's globals, nor on from an app, a store or a hub."""
    found: list[Any] = []
    level = list(start)
    seen = {id(x) for x in level} | {id(vars(builtins))}
    for _ in range(depth):
        below = []
        for thing in level:
            skip = id(thing.__globals__) if isinstance(thing, types.FunctionType) else None
            for x in gc.get_referents(thing):
                if id(x) in seen or id(x) == skip or isinstance(x, (types.ModuleType, type)):
                    continue
                seen.add(id(x))
                if isinstance(x, (FastAPI, ViewStore, TerminalHub)):
                    found.append(x)
                else:
                    below.append(x)
        level = below
    return found, seen


def _get(app: FastAPI, path: str = "/x") -> Any:
    with TestClient(app) as c:
        return c.get(path).json()


def _small_app(router: APIRouter, **options: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(router, **options)
    route_table.build_module_routes_once(app, own_routers=())
    return app


def _router(endpoint: Callable[..., Any], **options: Any) -> APIRouter:
    router = APIRouter(**options)
    router.add_api_route("/x", endpoint, methods=["GET"], name="x")
    return router


def test_the_table_and_the_schema_are_what_fastapi_builds_itself(data_root: Path, second_root: Path) -> None:
    _table(_app(second_root))  # so the app compared takes routes built for another
    ours, plain = _app(data_root), _app_built_by_fastapi(data_root)
    assert len(_table(plain)) > 500
    assert _table(ours) == _table(plain)

    with TestClient(ours) as a, TestClient(plain) as b:
        assert a.get("/openapi.json").content == b.get("/openapi.json").content


@pytest.mark.parametrize(("method", "path", "body", "status"), [
    ("GET", "/api/no-such-route", None, 404),
    ("GET", "/api/tasks/tk_none", None, 404),
    ("DELETE", "/api/tasks", None, 405),
    ("PUT", "/api/prefs", {"values": {"x": "1"}}, 405),
    ("GET", "/api/terminal/typing/none", None, 404),
    ("POST", "/api/tasks", ["not", "an", "object"], 422),
    ("POST", "/api/decisions", "text", 422),
    ("POST", "/api/prefs", None, 422),
])
def test_a_refusal_is_the_one_fastapi_gives_by_itself(
    data_root: Path, second_root: Path, method: str, path: str, body: Any, status: int,
) -> None:
    _table(_app(second_root))
    answers = []
    for app in (_app(data_root), _app_built_by_fastapi(data_root)):
        with TestClient(app) as c:
            r = c.request(method, path, json=body)
            answers.append((r.status_code, r.content, r.headers.get("allow")))
    assert answers[0] == answers[1]
    assert answers[0][0] == status


def test_two_apps_read_and_write_only_their_own_data(
    data_root: Path, second_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SP_ENABLE_TERMINAL", "1")
    first, second = _app(data_root), _app(second_root)

    def write(c: TestClient, word: str) -> None:
        for path, body in (
            ("/api/tasks", {"title": f"Task {word}", "project": "ALPHA", "description": word}),
            ("/api/decisions", {"decision_text": f"Decision {word}", "rationale": word, "project": "ALPHA"}),
            ("/api/agents/alpha-followup-2608-05/rename", {"name": f"agent-{word}"}),
            ("/api/terminal/groups", {"name": f"Group {word}", "color": 3}),
        ):
            r = c.post(path, json=body)
            assert r.status_code in (200, 201), (path, r.text)

    def read(c: TestClient) -> list[str]:
        out = []
        for path in ("/api/tasks", "/api/decisions", "/api/agent/alpha-followup-2608-05", "/api/terminal/groups"):
            r = c.get(path)
            assert r.status_code == 200, (path, r.text)
            out.append(r.text)
        return out

    with TestClient(first) as one, TestClient(second) as two:
        before = read(one), read(two)
        assert not any("first-word" in text or "second-word" in text for texts in before for text in texts)
        write(one, "first-word")
        assert all("first-word" in text for text in read(one))
        assert read(two) == before[1]
        write(two, "second-word")
        assert all("second-word" in text and "first-word" not in text for text in read(two))
        assert not any("second-word" in text for text in read(one))
        tokens = [c.get("/api/terminal/state", headers={"Sec-Fetch-Site": "same-origin"}).json()["token"] for c in (one, two)]
    assert tokens == [first.state.terminal_token, second.state.terminal_token]


def _is_plain(app: FastAPI) -> bool:
    """Whether every included router of the app is as FastAPI made it."""
    rows = [row for row in app.router.routes if isinstance(row, routing._IncludedRouter)]
    own = routing._IncludedRouter._build_effective_context
    return bool(rows) and all(
        "_build_effective_context" not in vars(row) and row._build_effective_context.__func__ is own for row in rows)


def test_the_first_app_of_a_process_is_left_to_fastapi(
    data_root: Path, second_root: Path, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server's own case: one app, and none of route_table's work is done for it."""
    routers = [row.original_router for row in _module_rows(_app(data_root))]
    for router in routers:  # as in a new process
        monkeypatch.delitem(vars(router), route_table._KEPT, raising=False)
    _next_app_is_the_first(monkeypatch)
    built.clear()

    with monkeypatch.context() as patch:
        for name in ("_fastapi_matches", "_differences", "_shareable", "_own_copy", "_BuiltRoutes"):
            patch.setattr(route_table, name, None)  # calling it would fail
        first = _app(data_root)
        with TestClient(first) as c:
            assert c.get("/api/tasks").status_code == 200
            assert c.post("/api/prefs", json={"values": {"x": "1"}}).status_code == 200
            assert c.get("/api/no-such-route").status_code == 404
            assert c.get("/openapi.json").status_code == 200
    assert _is_plain(first)
    assert not any(route_table._KEPT in vars(router) for router in routers)
    ordinary = _of_module_routers(built)
    assert len(ordinary) > 450

    built.clear()
    second = _app(second_root)
    assert not _is_plain(second)
    assert _table(second) == _table(first)
    assert Counter(_of_module_routers(built)) == Counter(ordinary)  # cold: built once more, and kept
    kept = [entry for router in routers for entry in _kept(router)]
    assert len(kept) == len(ordinary)
    # The first app has nothing in common with what is kept, not a node and not a field.
    theirs = _parts(*(entry[2] for entry in kept))
    mine = _parts(*(route.dependant for route in _module_routes(first)))
    assert not [x for key, x in mine.items() if key in theirs and isinstance(x, (Dependant, ModelField))]

    built.clear()
    third = _app(second_root)
    assert _table(third) == _table(first)
    assert _of_module_routers(built) == []


# ``python -m backend.server``, the command sp.py starts, run in a process that
# also notes each app create_app makes and, when asked, writes down what it sees.
WATCHED_SERVER = """
import json, runpy, sys, threading, time
from pathlib import Path
from fastapi import routing
from backend import route_table

asked, answer = map(Path, sys.argv[1:])
made, hook = [], route_table.build_module_routes_once

def noted(app, **kwargs):
    made.append(app)
    hook(app, **kwargs)

def tell():
    while not asked.exists():
        time.sleep(0.05)
    serving = sys.modules["backend.server"]._app
    rows = [row for row in serving.router.routes if isinstance(row, routing._IncludedRouter)]
    own = routing._IncludedRouter._build_effective_context
    draft = answer.with_suffix(".draft")
    draft.write_text(json.dumps({
        "apps made": len(made),
        "the one that serves": [app is serving for app in made],
        "a first app was seen": route_table._seen_first_app,
        "routers": len(rows) > 50,
        "routers used": any(row._effective_candidates_version is not None for row in rows),
        "routers not FastAPI's own": sum(
            "_build_effective_context" in vars(row) or row._build_effective_context.__func__ is not own for row in rows),
        "routers that keep builds": sum(route_table._KEPT in vars(row.original_router) for row in rows),
    }), encoding="utf-8")
    draft.replace(answer)

route_table.build_module_routes_once = noted
threading.Thread(target=tell, daemon=True).start()
sys.argv[1:] = []
runpy.run_module("backend.server", run_name="__main__", alter_sys=True)
"""


def test_the_server_as_it_is_started_makes_one_app_and_shares_nothing(data_root: Path, tmp_path: Path) -> None:
    """Uvicorn asks backend.server for its app twice; anything that made one before would make the server's the second."""
    asked, answer = tmp_path / "asked", tmp_path / "answer.json"
    served = Server(data_root, tmp_path, ("-c", WATCHED_SERVER, str(asked), str(answer)))  # has answered /api/health
    try:
        with urllib.request.urlopen(f"{served.url}/api/tasks", timeout=60) as r:
            assert r.status == 200 and "tk_alpha_auth" in r.read().decode()
        assert served.post("/api/prefs", {"values": {"x": "1"}})
        asked.touch()
        for _ in range(600):
            if answer.exists() or served.proc.poll() is not None:
                break
            time.sleep(0.05)
        assert json.loads(answer.read_text(encoding="utf-8")) == {
            "apps made": 1, "the one that serves": [True], "a first app was seen": True,
            "routers": True, "routers used": True, "routers not FastAPI's own": 0, "routers that keep builds": 0,
        }
    finally:
        served.stop()


def test_of_two_apps_made_at_once_exactly_one_is_the_first(
    data_root: Path, second_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _next_app_is_the_first(monkeypatch)
    together = threading.Barrier(2, timeout=60)
    hook = route_table.build_module_routes_once

    def at_once(app: FastAPI, **kwargs: Any) -> None:
        together.wait()
        hook(app, **kwargs)

    monkeypatch.setattr(route_table, "build_module_routes_once", at_once)
    apps: list[Any] = [None, None]

    def make(n: int, root: Path) -> None:
        apps[n] = _app(root)

    threads = [threading.Thread(target=make, args=(n, root)) for n, root in enumerate((data_root, second_root))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(_is_plain(app) for app in apps) == [False, True]
    assert _table(apps[0]) == _table(apps[1])


def test_no_route_of_one_app_leads_to_another(data_root: Path, second_root: Path) -> None:
    first, second = _app(data_root), _app(second_root)
    assert len(_module_routes(first)) == len(_module_routes(second)) > 450
    for app in (first, second):
        own = {id(app), id(app.state.store), id(app.state.terminal_hub)}
        reached = {id(x) for x in _reached(context._effective_route for context in _routes(app))}
        assert {id(app), id(app.state.terminal_hub)} <= reached  # the walk does arrive at what a route holds
        assert reached <= own
    kept = [entry for row in _module_rows(first) for entry in _kept(row.original_router)]
    assert len(kept) == len(_module_routes(first))
    assert all(built.original_route is built.app is None for _ref, _state, built in kept)
    assert _reached(kept) == []


Named = TypeAliasType("Named", int)


class _ByKey(APIKeyHeader):
    """A dependency that is an object with a call."""


@pytest.fixture()
def _unusual_route() -> Iterator[None]:
    """An ordinary route of a module router with the kinds of annotation and dependency no route of ours has yet."""
    def before_it() -> None: ...

    def endpoint(
        word: Literal["a", "b"] = "a", many: Optional[list[int]] = None, named: Named = 1,  # type: ignore[valid-type]
        key: str | None = Depends(_ByKey(name="x-key", auto_error=False)),
    ) -> Literal["ok"]:
        return "ok"

    prefs.router.add_api_route("/api/unusual", endpoint, methods=["GET"], dependencies=[Depends(before_it)])
    yield
    prefs.router.routes.pop()
    prefs.router._mark_routes_changed()


@pytest.mark.usefixtures("_unusual_route")
def test_a_handed_out_route_shares_only_what_cannot_be_changed(data_root: Path, second_root: Path) -> None:
    first, second = _app(data_root), _app(second_root)
    assert "/api/unusual" in [route.path for route in _module_routes(first)]
    kept = [built for row in _module_rows(first) for _ref, _state, built in _kept(row.original_router)]
    assert "/api/unusual" in [built.path for built in kept]

    def parts(app: FastAPI) -> dict[int, Any]:
        own = {"original_route", "app", "dependency_overrides_provider"}
        return _parts(*(value for route in _module_routes(app) for name, value in vars(route).items() if name not in own))

    one, two, unseen = parts(first), parts(second), _parts(*kept)
    fields = [x for x in one.values() if isinstance(x, ModelField)]
    assert fields and all(id(x) in two and id(x) in unseen for x in fields)  # the shared part: built once
    for left, right in ((one, two), (one, unseen), (two, unseen)):
        assert {type(x).__name__ for key, x in left.items() if key in right and not _may_be_shared(x)} == set()


def _store_of(app: FastAPI) -> Callable[[], ViewStore]:
    return lambda: app.state.store


def _passing_through(dependant: Any) -> None:
    """An integration that follows every call of a route: wraps them in place, the answers unchanged."""
    call = dependant.call
    dependant.call = functools.wraps(call)(lambda *args, **kwargs: call(*args, **kwargs))
    for below in dependant.dependencies:
        _passing_through(below)


def test_nothing_that_is_kept_changes_however_apps_are_used(
    data_root: Path, second_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared fields, settings and adapters are only read: said by route_table, held here."""
    def use(app: FastAPI) -> None:
        with TestClient(app) as c:
            assert c.get("/api/tasks").status_code == 200
            assert c.get("/api/prefs").status_code == 200
            assert c.post("/api/prefs", json={"values": {"x": "1"}}).status_code == 200
            assert c.post("/api/prefs").status_code == 422
            assert c.get("/api/timeline?limit=none").status_code in (200, 422)
            assert c.get("/api/no-such-route").status_code == 404
            assert c.get("/openapi.json").status_code == 200

    first = _app(data_root)
    assert _module_routes(first)
    routers = [row.original_router for row in _module_rows(first)]
    nodes = {id(x) for router in routers for _ref, _state, built in _kept(router)
             for x in _parts(built).values() if isinstance(x, Dependant)}
    assert nodes
    handed_out = [first]
    with _kept_untouched(*routers):
        use(first)
        handed_out.append(_app(second_root))
        handed_out[-1].dependency_overrides[deps.get_store] = _store_of(first)
        use(handed_out[-1])
        for replace in (_replace_code, _replace_name):
            with monkeypatch.context() as patch:
                replace(patch, _passing_through)
                handed_out.append(_app(second_root))
                use(handed_out[-1])
                use(first)
        use(_app_built_by_fastapi(second_root))  # FastAPI's own build of the same endpoints
        handed_out.append(_app(second_root))
        use(handed_out[-1])
    for app in handed_out:
        _found, seen = _walk(context._effective_route for context in _routes(app))
        assert not nodes & seen


def test_a_dependency_override_acts_on_its_own_app_only(data_root: Path, second_root: Path) -> None:
    first, second = _app(data_root), _app(second_root)
    with TestClient(first) as one, TestClient(second) as two:
        assert one.post("/api/prefs", json={"values": {"whose": "first"}}).status_code == 200
        assert two.post("/api/prefs", json={"values": {"whose": "second"}}).status_code == 200

        def whose() -> list[str]:
            return [c.get("/api/prefs").json()["prefs"]["whose"] for c in (one, two)]

        assert whose() == ["first", "second"]
        # Both at once, each to the other's: an override that leaked either way gives the same word twice.
        first.dependency_overrides[deps.get_store] = lambda: second.state.store
        second.dependency_overrides[deps.get_store] = lambda: first.state.store
        assert whose() == ["second", "first"]
        first.dependency_overrides.clear()
        assert whose() == ["first", "first"]
        second.dependency_overrides.clear()
        assert whose() == ["first", "second"]


def test_an_override_of_a_dependency_s_dependency_acts_on_its_own_app_only() -> None:
    def inner() -> str:
        return "plain"

    def outer(value: str = Depends(inner)) -> str:
        return f"outer {value}"

    def endpoint(value: str = Depends(outer)) -> str:
        return value

    router = _router(endpoint)
    first, second, third = (_small_app(router) for _ in range(3))
    first.dependency_overrides[inner] = lambda: "one"
    second.dependency_overrides[inner] = lambda: "two"
    assert [_get(app) for app in (first, second, third, first)] == ["outer one", "outer two", "outer plain", "outer one"]


def test_a_later_app_builds_no_module_route_again(
    data_root: Path, second_root: Path, built: list[Build],
) -> None:
    """Red after a FastAPI upgrade: read the new version as route_table.KNOWN_FASTAPI says, then add it."""
    differences = route_table._differences()
    assert differences == [], f"a FastAPI nobody read, see route_table.KNOWN_FASTAPI: {', '.join(differences)}"
    with TestClient(_app(data_root)) as c:
        assert c.get("/api/no-such-route").status_code == 404
    second = _app(second_root)
    built.clear()
    with TestClient(second) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.get("/api/no-such-route").status_code == 404
    assert built and _of_module_routers(built) == []


def test_the_first_requests_of_two_apps_at_once_build_each_route_once(
    data_root: Path, second_root: Path, built: list[Build],
) -> None:
    apps = _app(data_root), _app(second_root)
    _forget_builds(apps[0])
    built.clear()
    together = threading.Barrier(2, timeout=60)
    answers: list[Any] = [None, None]

    def first_request(n: int) -> None:
        c = TestClient(apps[n])
        together.wait()
        answers[n] = c.get("/api/no-such-route")

    threads = [threading.Thread(target=first_request, args=(n,)) for n in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [r.status_code for r in answers] == [404, 404]
    expected = Counter(route.path for route in _module_routes(apps[0]))
    assert Counter(_of_module_routers(built)) == expected
    assert _table(apps[0]) == _table(apps[1])


def test_no_module_router_holds_a_nested_router(data_root: Path) -> None:
    """Not about FastAPI's version: a nested router works, but its routes are built again for every app."""
    nested = [route for row in _module_rows(_app(data_root)) for route in row.original_router.routes
              if isinstance(route, routing._IncludedRouter)]
    assert nested == [], "a nested router is not shared between apps: include it in server._register_routers instead"


def test_a_nested_router_is_built_for_each_app_and_keeps_its_overrides(built: list[Build]) -> None:
    def word() -> str:
        return "plain"

    outer = APIRouter()
    outer.include_router(_router(lambda value=Depends(word): value), prefix="/nested")
    first, second = _small_app(outer), _small_app(outer)
    first.dependency_overrides[word] = lambda: "one"
    built.clear()
    assert [_get(app, "/nested/x") for app in (first, second)] == ["one", "plain"]
    assert [build.path for build in built] == ["/nested/x", "/nested/x"]


def test_each_set_of_include_options_has_its_own_builds(built: list[Build]) -> None:
    router = _router(lambda: "x")
    for prefix, builds in (("/other", ["/other/x"]), ("", ["/x"]), ("", []), ("/other", [])):
        app = _small_app(router, prefix=prefix)
        built.clear()
        with TestClient(app) as c:
            assert c.get(f"{prefix}/x").json() == "x"
            assert c.get("/x" if prefix else "/other/x").status_code == 404
        assert [build.path for build in built] == builds


def _holding(app: FastAPI) -> Callable[..., str]:
    def of_one_app() -> str:
        return app.title

    return of_one_app


@pytest.mark.parametrize("option", ["dependencies", "callbacks", "responses", "generate_unique_id_function"])
def test_options_that_may_hold_an_app_are_not_kept(option: str, built: list[Build]) -> None:
    router = _router(lambda: "x")
    for _ in range(2):
        app = FastAPI()
        of_this_app: dict[str, Any] = {
            "dependencies": [Depends(_holding(app))],
            "callbacks": [routing.APIRoute("/callback", _holding(app))],
            "responses": {418: {"description": "a teapot"}},
            "generate_unique_id_function": lambda route, app=app: route.name,
        }
        app.include_router(router, **{option: of_this_app[option]})
        route_table.build_module_routes_once(app, own_routers=())
        built.clear()
        assert _get(app) == "x"
        assert [build.path for build in built] == ["/x"]
    assert route_table._KEPT not in vars(router)


def test_nothing_is_made_ready_for_a_router_already_known(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _app(data_root)
    monkeypatch.setattr(route_table, "_BuiltRoutes", None)  # calling it would fail
    _app(data_root)


def _new_dependency(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route, "dependencies", [Depends(_refuse)])


def _dependency_added_in_place(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    route.dependencies.append(Depends(_refuse))


def _dependency_replaced_in_place(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    route.dependencies[0] = Depends(_refuse)


def _new_endpoint(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route, "endpoint", _refuse)


def _new_status(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route, "status_code", 418)


def _refuse() -> None:
    raise HTTPException(status_code=418)


@pytest.mark.parametrize("change", [
    _new_dependency, _dependency_added_in_place, _dependency_replaced_in_place, _new_endpoint, _new_status,
])
def test_a_route_changed_after_it_was_built_is_built_again(
    change: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(lambda: "x", dependencies=[Depends(lambda: None)])
    assert _get(_small_app(router)) == "x"
    change(router.routes[0], monkeypatch)
    with TestClient(_small_app(router)) as c:
        assert c.get("/x").status_code == 418
    monkeypatch.undo()


class _Inner(BaseModel):
    b: int = 1
    c: int = 2


class _Outer(BaseModel):
    a: _Inner = _Inner()


def test_a_change_deep_inside_a_route_s_settings_is_seen() -> None:
    router = APIRouter()
    router.add_api_route(
        "/x", lambda: _Outer(), methods=["GET"], response_model=_Outer, response_model_include={"a": {"b"}},
        responses={404: {"description": "old"}}, openapi_extra={"x-notes": {"list": ["first"]}},
    )
    route: Any = router.routes[0]

    def answers() -> tuple[Any, Any]:
        app = _small_app(router)
        plain = FastAPI()
        plain.include_router(router)
        got = _get(app), _get(app, "/openapi.json")
        assert got == (_get(plain), _get(plain, "/openapi.json"))
        return got

    body, schema = answers()
    assert body == {"a": {"b": 1}} and "_Refusal" not in schema["components"]["schemas"]
    route.responses[404]["model"] = _Refusal
    assert "_Refusal" in answers()[1]["components"]["schemas"]
    route.openapi_extra["x-notes"]["list"].append("second")
    assert answers()[1]["paths"]["/x"]["get"]["x-notes"] == {"list": ["first", "second"]}
    route.openapi_extra["x-notes"]["list"][0] = "other"
    assert answers()[1]["paths"]["/x"]["get"]["x-notes"] == {"list": ["other", "second"]}
    route.response_model_include["a"].add("c")
    assert answers()[0] == {"a": {"b": 1, "c": 2}}


class _Refusal(BaseModel):
    detail: str


def test_a_router_s_own_defaults_changed_later_are_seen() -> None:
    router = _router(lambda: "x")
    assert _get(_small_app(router)) == "x"
    router.default_response_class = PlainTextResponse
    with TestClient(_small_app(router)) as c:
        assert c.get("/x").headers["content-type"].startswith("text/plain")


def test_a_removed_route_is_not_kept_alive() -> None:
    router = _router(lambda: "x")
    router.add_api_route("/temporary", lambda: "t", methods=["GET"])
    assert _get(_small_app(router), "/temporary") == "t"
    assert len(_kept(router)) == 2
    router.routes.pop()
    router._mark_routes_changed()
    gc.collect()
    assert len(_kept(router)) == 1
    assert _get(_small_app(router)) == "x"


def _wrap_call(dependant: Any) -> None:
    """What an integration does to follow a call: in place, on the dependant it is given."""
    call = dependant.call

    @functools.wraps(call)
    def counted(*args: Any, **kwargs: Any) -> Any:
        return f"<{call(*args, **kwargs)}>"

    dependant.call = counted


def _another_dependency(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    route.dependencies.append(Depends(lambda: None))


def _another_endpoint(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route, "endpoint", lambda: "x")


def _a_wrapper_below(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    get_dependant = dependencies_utils.get_dependant

    def wrapping_get_dependant(**kwargs: Any) -> Any:
        dependant = get_dependant(**kwargs)
        _passing_through(dependant)
        return dependant

    monkeypatch.setattr(dependencies_utils, "get_dependant", wrapping_get_dependant)
    monkeypatch.setattr(route, "summary", "changed too, or the build before it is still right")


@pytest.mark.parametrize("change", [_another_dependency, _another_endpoint, _a_wrapper_below])
def test_a_route_that_cannot_be_kept_is_built_once_for_each_app(
    change: Callable[..., None], built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(lambda value=Depends(lambda: "x"): value)
    route: Any = router.routes[0]
    assert _get(_small_app(router)) == "x"
    assert len(_kept(router)) == 1
    with monkeypatch.context() as patch:
        change(route, patch)
        for _ in range(3):
            built.clear()
            assert _get(_small_app(router)) == "x"
            assert [build.path for build in built] == ["/x"]
            assert _kept(router) == []  # nor what was built before the change
    if change is not _another_dependency:  # put back by the patch: shared again
        assert _get(_small_app(router)) == "x"
        built.clear()
        assert _get(_small_app(router)) == "x"
        assert built == [] and len(_kept(router)) == 1


def _in_a_circle(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    circle: dict[str, Any] = {}
    circle["self"] = circle
    route.custom_meta = circle


def _raising(name: str) -> Callable[..., None]:
    def change(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        owner = route_table._BuiltRoutes if hasattr(route_table._BuiltRoutes, name) else route_table
        work = getattr(owner, name)

        def raising(*args: Any) -> Any:
            if any(x is route or getattr(x, "path", "") == "/x" for x in args):
                raise ZeroDivisionError("on purpose")
            return work(*args)

        monkeypatch.setattr(owner, name, raising)
    return change


@pytest.mark.parametrize("change", [
    _in_a_circle, *(_raising(name) for name in ("_shareable", "_state", "_build", "_own_copy"))],
    ids=["circle", "match", "snapshot", "build", "copy"])
@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
def test_an_error_in_the_shared_path_leaves_the_route_to_fastapi(
    warm: bool, change: Callable[..., None], built: list[Build], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = _router(lambda: "x")
    router.add_api_route("/other", lambda: "other", methods=["GET"])
    route: Any = router.routes[0]
    if warm:
        assert _get(_small_app(router)) == "x"
    change(route, monkeypatch)
    caplog.set_level(logging.DEBUG, "sp.routes")
    for n in range(2):
        built.clear()
        caplog.clear()
        with TestClient(_small_app(router)) as c:
            assert (c.get("/x").status_code, c.get("/x").json()) == (200, "x")
            assert c.get("/other").json() == "other"
        assert "/x" in [build.path for build in built]
        assert ("/other" in [build.path for build in built]) is (n == 0 and not warm)  # shared all the same
        assert [built.path for _ref, _state, built in _kept(router)] == ["/other"]
        said = [record.getMessage() for record in caplog.records if record.name == "sp.routes"]
        assert len(said) == 1 and said[0].startswith("route /x is left to FastAPI: ") and "purpose" not in said[0]


def test_only_the_death_of_its_own_route_drops_what_is_kept() -> None:
    router = _router(lambda: "x")
    assert _get(_small_app(router)) == "x"
    [kept] = vars(router)[route_table._KEPT].values()
    [(route_id, (own_ref, _state, _built))] = kept._built.items()
    gone = weakref.ref(_router(lambda: "gone").routes[0])
    gc.collect()
    assert gone() is None
    kept._drop(route_id, gone)  # the callback of a route that had this id before
    assert len(_kept(router)) == 1
    kept._drop(route_id, own_ref)
    assert _kept(router) == []


def test_another_class_in_the_place_of_apiroute_is_not_shared(
    built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Own(routing.APIRoute):
        def get_route_handler(self) -> Any:  # its own, so nothing else tells the two classes apart
            return super().get_route_handler()

    monkeypatch.setattr(routing, "APIRoute", Own)
    router = _router(lambda: "x", route_class=Own)
    built.clear()
    assert [_get(_small_app(router)) for _ in range(3)] == ["x"] * 3
    assert [build.path for build in built] == ["/x"] * 3 and _kept(router) == []


def test_a_route_class_that_wraps_the_call_wraps_it_once_for_each_app() -> None:
    made_for: list[Any] = []

    class Wrapping(routing.APIRoute):
        def get_route_handler(self) -> Any:
            context: Any = routing._effective_route_context_var.get() or self
            made_for.append(context.dependency_overrides_provider)
            _wrap_call(context.dependant)
            return super().get_route_handler()

    def endpoint() -> str:
        return "x"

    router = _router(endpoint, route_class=Wrapping)
    made_for.clear()
    apps = [_small_app(router) for _ in range(3)]
    assert [_get(app) for app in apps] == ["<x>"] * 3
    assert made_for == apps  # one handler for each app, none for no app
    assert _kept(router) == []


def test_a_route_class_of_its_own_is_built_for_each_app(built: list[Build]) -> None:
    class Own(routing.APIRoute):
        pass

    router = _router(lambda: "x", route_class=Own)
    built.clear()
    assert [_get(_small_app(router)) for _ in range(2)] == ["x", "x"]
    assert [build.path for build in built] == ["/x", "/x"] and _kept(router) == []


@pytest.mark.parametrize("where", ["class", "route", "get_request_handler"])
def test_an_integration_that_wraps_the_call_wraps_it_once_for_each_app(
    where: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def endpoint() -> str:
        return "x"

    router = _router(endpoint)
    route: Any = router.routes[0]
    made_for: list[Any] = []
    if where == "get_request_handler":
        make = routing.get_request_handler

        def wrapping_make(dependant: Any, *args: Any, **kwargs: Any) -> Any:
            _wrap_call(dependant)
            return make(dependant, *args, **kwargs)

        monkeypatch.setattr(routing, "get_request_handler", wrapping_make)
    else:
        plain = routing.APIRoute.get_route_handler

        def wrapping(self: Any = route) -> Any:
            context: Any = routing._effective_route_context_var.get() or self
            made_for.append(context.dependency_overrides_provider)
            _wrap_call(context.dependant)
            return plain(self)

        monkeypatch.setattr(routing.APIRoute if where == "class" else route, "get_route_handler", wrapping,
                            raising=False)
    apps = [_small_app(router) for _ in range(3)]
    assert [_get(app) for app in apps] == ["<x>"] * 3
    if where != "get_request_handler":
        # Known not to be shareable before a build, so no handler is made for no app.
        assert [app for app in made_for if app is None or app in apps] == apps
    assert _kept(router) == []


def _wrap_call_below(dependant: Any) -> None:
    for below in dependant.dependencies:
        _wrap_call(below)


def _replace_name(monkeypatch: pytest.MonkeyPatch, wrap: Callable[[Any], None]) -> None:
    make = routing.get_request_handler

    def wrapping_make(dependant: Any, *args: Any, **kwargs: Any) -> Any:
        wrap(dependant)
        return make(dependant, *args, **kwargs)

    monkeypatch.setattr(routing, "get_request_handler", wrapping_make)


def _replace_code(monkeypatch: pytest.MonkeyPatch, wrap: Callable[[Any], None]) -> None:
    """The same function object with other code: no look at names or identities shows it."""
    make = routing.get_request_handler
    names: Any = vars(routing)
    monkeypatch.setitem(names, "_test_make", types.FunctionType(make.__code__, names, "make", make.__defaults__))
    monkeypatch.setitem(names, "_test_wrap", wrap)

    def wrapping_make(dependant: Any, *args: Any, **kwargs: Any) -> Any:
        _test_wrap(dependant)  # type: ignore[name-defined]  # noqa: F821
        return _test_make(dependant, *args, **kwargs)  # type: ignore[name-defined]  # noqa: F821

    monkeypatch.setattr(make, "__code__", wrapping_make.__code__)


@pytest.mark.parametrize("earlier", ["first of the process", "later"])
@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
@pytest.mark.parametrize("replace", [_replace_name, _replace_code])
@pytest.mark.parametrize(("wrap", "wrapped"), [(_wrap_call, "<x dep>"), (_wrap_call_below, "x <dep>")])
def test_an_integration_put_in_later_changes_only_the_apps_made_under_it(
    earlier: str, warm: bool, replace: Callable[..., None], wrap: Callable[[Any], None], wrapped: str,
    monkeypatch: pytest.MonkeyPatch, built: list[Build],
) -> None:
    def word() -> str:
        return "dep"

    def endpoint(value: str = Depends(word)) -> str:
        return f"x {value}"

    router = _router(endpoint)
    if earlier == "first of the process":
        _next_app_is_the_first(monkeypatch)
    before = _small_app(router)
    assert _is_plain(before) is (earlier == "first of the process")
    if warm:
        assert _get(before) == "x dep"
        assert _get(_small_app(router)) == "x dep"  # what is kept is built
    untouched = _kept_untouched(router) if warm else nullcontext()
    with untouched:
        with monkeypatch.context() as patch:
            made: list[Any] = []

            def counted_wrap(dependant: Any) -> None:
                made.append(dependant)
                wrap(dependant)

            replace(patch, counted_wrap)
            built.clear()
            under = [_small_app(router) for _ in range(3)]
            assert [_get(app) for app in under] == [wrapped] * 3
            assert len(made) == 3  # a handler for each app, none for what is kept
            if replace is _replace_name:
                assert len(built) == 3  # FastAPI's ordinary path, for each app
            if warm:
                assert _get(before) == "x dep"
        assert [_get(app) for app in under] == [wrapped] * 3
        built.clear()
        assert [_get(_small_app(router)) for _ in range(2)] == ["x dep"] * 2
        assert _get(before) == "x dep"
    if warm:
        assert built == []


def test_a_call_wrapped_while_the_route_is_built_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    def word() -> str:
        return "dep"

    router = _router(lambda value=Depends(word): value)
    get_dependant = dependencies_utils.get_dependant

    def wrapping_get_dependant(**kwargs: Any) -> Any:
        dependant = get_dependant(**kwargs)
        _wrap_call(dependant)
        return dependant

    with monkeypatch.context() as patch:
        patch.setattr(dependencies_utils, "get_dependant", wrapping_get_dependant)  # as it calls itself, below
        assert [_get(_small_app(router)) for _ in range(2)] == ["<dep>"] * 2
        assert _kept(router) == []
    assert _get(_small_app(router)) == "dep"


def test_an_unknown_fastapi_builds_every_app_by_itself(data_root: Path, built: list[Build]) -> None:
    _table(_app(data_root))
    app = _app_built_by_fastapi(data_root)
    built.clear()
    _table(app)
    assert len(_of_module_routers(built)) > 450


def test_a_changed_private_class_under_a_known_version_builds_every_app_by_itself(
    data_root: Path, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _table(_app(data_root))
    context: Any = routing._RouterIncludeContext
    known = context.__dataclass_fields__
    renamed = dataclasses.field()
    renamed.name = "added_upstream"
    renamed._field_type = known["prefix"]._field_type  # type: ignore[attr-defined]
    monkeypatch.setattr(context, "__dataclass_fields__", {**known, "added_upstream": renamed})

    assert route_table._differences() == ["_RouterIncludeContext.added_upstream is new"]
    app = _app(data_root)
    assert _is_plain(app)
    built.clear()
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.get("/api/no-such-route").status_code == 404
    assert len(_of_module_routers(built)) > 450


@pytest.mark.parametrize("path", [*route_table._KNOWN_SYMBOLS, *route_table._BUILD_FUNCTIONS])
def test_a_missing_private_name_is_not_a_known_fastapi(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert route_table._fastapi_matches()
    owner: Any = routing
    *parents, name = path.split(".")
    for parent in parents:
        owner = getattr(owner, parent)
    with monkeypatch.context() as patch:
        patch.delattr(owner, name)
        assert f"no fastapi.routing.{path}" in route_table._differences()
        assert not route_table._fastapi_matches()


def test_every_function_a_build_goes_through_is_watched() -> None:
    """Read from FastAPI's code: what fastapi.routing calls by name, from its two builders on."""
    todo: list[Any] = [routing._EffectiveRouteContext.from_api_route, routing.APIRoute.get_route_handler]
    names: set[str] = set()
    while todo:
        for name in todo.pop().__code__.co_names:
            found = getattr(routing, name, None)
            if isinstance(found, types.FunctionType) and found.__module__ != "typing" and name not in names:
                names.add(name)
                todo += [found] if found.__module__ == routing.__name__ else []
    assert names == set(route_table._BUILD_FUNCTIONS)


@pytest.mark.parametrize(("module", "name"), [
    ("fastapi.datastructures", "DefaultPlaceholder"), ("fastapi.utils", "generate_unique_id"),
    ("fastapi.dependencies.models", "Dependant"),
    ("fastapi.routing", "get_request_handler"), ("fastapi.routing", "_IncludedRouter"),
])
def test_a_fastapi_without_an_internal_name_still_serves(
    module: str, name: str, data_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module is read anew where the name is gone, as at a server's start."""
    spec: Any = importlib.util.spec_from_file_location("backend.route_table_read_anew", route_table.__file__)
    anew: Any = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patch:
        patch.delattr(importlib.import_module(module), name)
        spec.loader.exec_module(anew)
    assert any(name in difference for difference in anew._differences())
    anew._seen_first_app = True
    monkeypatch.setattr(server, "route_table", anew)
    app = _app(data_root)
    assert _is_plain(app)
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.get("/api/no-such-route").status_code == 404


def test_a_server_starts_without_a_private_class_it_would_share_with(
    data_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        patch.delattr(routing, "_EffectiveRouteContext")
        app = _app(data_root)
    assert _is_plain(app)
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
