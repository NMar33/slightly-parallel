"""The module routers' built routes are shared from the second app of a process on, and change nothing.

An app takes them already built (route_table.py); the same app with FastAPI's
own building is what every answer here is compared with.

On a FastAPI version nobody read, every app is built by FastAPI itself. A test
that takes ``shares`` runs with the installed version as it is and, where that
is a known one, again as if it were unknown; of the tests with whole servers
only one runs again. The id says which. On an unknown version a test relies on nothing private of FastAPI:
it holds that route_table changed nothing and that the answers are FastAPI's.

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
import sys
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
import fastapi
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, routing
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

# By the version alone: a known one that is not recognized any more must be red here, not taken for unknown.
FASTAPI_KNOWN = fastapi.__version__ in route_table.KNOWN_FASTAPI
UNKNOWN_VERSION = "0.999.0"
LOCK = Path(__file__).parents[1] / "requirements.lock"


def _internal(module: str, name: str) -> Any:
    """A private name of FastAPI; None where this version has none, and there no test needs it."""
    try:
        return getattr(importlib.import_module(module), name, None)
    except ImportError:
        return None


ModelField = _internal("fastapi._compat", "ModelField")
DefaultPlaceholder = _internal("fastapi.datastructures", "DefaultPlaceholder")
Dependant = _internal("fastapi.dependencies.models", "Dependant")
dependencies_utils = _internal("fastapi.dependencies", "utils")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    installed = "fastapi-known" if FASTAPI_KNOWN else "fastapi-unknown"
    if "shares" in metafunc.fixturenames:
        # Tests with whole servers (data_root) build 500 routes an app: under the faked version only this one does,
        # beside test_an_unknown_version_builds_every_app_by_itself. All run on an unknown version that is installed.
        again = FASTAPI_KNOWN and (
            "data_root" not in metafunc.fixturenames
            or metafunc.function is test_of_two_apps_made_at_once_exactly_one_is_the_first)
        metafunc.parametrize("shares", [installed, *["fastapi-unknown-faked"] * again], indirect=True)
    elif "installed" in metafunc.fixturenames:  # says in the id what the test could check
        metafunc.parametrize("installed", [installed])


@pytest.fixture()
def shares(request: pytest.FixtureRequest) -> Iterator[bool]:
    """Whether apps share builds. Where they do not, every app of the test is held to be FastAPI's own."""
    if request.param == "fastapi-known":
        yield True
        return
    hook = route_table.build_module_routes_once
    seen: list[Any] = []

    def rows(app: FastAPI) -> list[Any]:
        return [(id(row), {name: id(value) for name, value in getattr(row, "__dict__", {}).items()})
                for row in app.router.routes]

    def watched(app: FastAPI, **kwargs: Any) -> None:
        before = rows(app)
        hook(app, **kwargs)
        assert rows(app) == before, "route_table changed an app on a FastAPI nobody read"
        seen.extend(getattr(row, "original_router", None) for row in app.router.routes)

    with pytest.MonkeyPatch.context() as patch:
        if FASTAPI_KNOWN:
            patch.setattr(fastapi, "__version__", UNKNOWN_VERSION)
        for router in _module_routers():  # kept by an earlier test
            patch.delitem(vars(router), route_table._KEPT, raising=False)
        patch.setattr(route_table, "build_module_routes_once", watched)
        yield False
        assert not [x for x in (*_module_routers(), *seen) if route_table._KEPT in getattr(x, "__dict__", {})]


def _module_routers() -> list[APIRouter]:
    """The product's routers that are module objects, found without FastAPI's classes."""
    return [value for name, module in list(sys.modules.items()) if name.startswith("backend.")
            for value in list(vars(module).values()) if isinstance(value, APIRouter)]


@pytest.fixture(autouse=True)
def _a_first_app_was_made(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_table, "_seen_first_app", True)


def _next_app_is_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_table, "_seen_first_app", False)


def _app(root: Path) -> FastAPI:
    return create_app(data_root=root, watch=False, run_monitor=False)


def _app_built_by_fastapi(root: Path) -> FastAPI:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(route_table, "build_module_routes_once", lambda app, **_: None)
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
    """Every route FastAPI builds, as it builds it. Seen on a known version only."""
    seen: list[Build] = []
    if not FASTAPI_KNOWN:
        return seen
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


def _table(app: FastAPI, shares: bool = True) -> Any:
    """Every route in the order it is tried, with all that decides its answer, in OpenAPI or not.

    Of an app that shares nothing, only what any FastAPI tells: the schema."""
    if not shares:
        return app.openapi()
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


def _answer(app: FastAPI, path: str = "/x") -> Any:
    """What a request comes to: also the error, where a version cannot do what a test does to it."""
    try:
        with TestClient(app) as c:
            r = c.get(path)
            return r.status_code, r.headers.get("content-type"), r.text
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__


def _built_by_fastapi(router: APIRouter, **options: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(router, **options)
    return app


def _answers_as_fastapi(router: APIRouter, expected: Any, *apps: FastAPI, path: str = "/x", **options: Any) -> None:
    """Three new apps, or the given ones, answer what the router answers without route_table.

    ``expected``, a body or a status, is what the known version answers; an unknown one may differ in it."""
    own = _answer(_built_by_fastapi(router, **options), path)
    answers = [_answer(app, path) for app in apps or [_small_app(router, **options) for _ in range(3)]]
    assert answers == [own] * len(answers)
    if FASTAPI_KNOWN:
        assert own[0] == expected if isinstance(expected, int) else (own[0], json.loads(own[2])) == (200, expected)


def _small_app(router: APIRouter, **options: Any) -> FastAPI:
    app = _built_by_fastapi(router, **options)
    route_table.build_module_routes_once(app, own_routers=())
    return app


def _router(endpoint: Callable[..., Any], **options: Any) -> APIRouter:
    router = APIRouter(**options)
    router.add_api_route("/x", endpoint, methods=["GET"], name="x")
    return router


def test_the_table_and_the_schema_are_what_fastapi_builds_itself(
    shares: bool, data_root: Path, second_root: Path,
) -> None:
    _table(_app(second_root), shares)  # so the app compared takes routes built for another
    ours, plain = _app(data_root), _app_built_by_fastapi(data_root)
    assert len(_table(plain) if shares else plain.openapi()["paths"]) > (500 if shares else 400)
    assert _table(ours, shares) == _table(plain, shares)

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
    installed: str, data_root: Path, second_root: Path, method: str, path: str, body: Any, status: int,
) -> None:
    _table(_app(second_root), installed == "fastapi-known")
    answers = []
    for app in (_app(data_root), _app_built_by_fastapi(data_root)):
        with TestClient(app) as c:
            r = c.request(method, path, json=body)
            answers.append((r.status_code, r.content, r.headers.get("allow")))
    assert answers[0] == answers[1]
    assert answers[0][0] == status


@pytest.mark.usefixtures("shares")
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
    """Whether every row of the app's table is as FastAPI made it: the hook works by this attribute alone."""
    return bool(app.router.routes) and not any(
        "_build_effective_context" in getattr(row, "__dict__", {}) for row in app.router.routes)


def test_the_first_app_of_a_process_is_left_to_fastapi(
    shares: bool, data_root: Path, second_root: Path, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server's own case: one app, and none of route_table's work is done for it."""
    _app(data_root)
    routers = _module_routers()
    assert len(routers) > 50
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
    if not shares:
        later = [_app(second_root) for _ in range(2)]
        assert [_is_plain(app) for app in later] == [True, True]
        assert [app.openapi() for app in later] == [first.openapi()] * 2
        return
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
from fastapi import APIRouter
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
    rows = serving.router.routes
    routers = [value for name, module in list(sys.modules.items()) if name.startswith("backend.")
               for value in list(vars(module).values()) if isinstance(value, APIRouter)]
    draft = answer.with_suffix(".draft")
    draft.write_text(json.dumps({
        "apps made": len(made),
        "the one that serves": [app is serving for app in made],
        "a first app was seen": route_table._seen_first_app,
        "routes and routers": len(rows) > 50 and len(routers) > 50,
        "its schema was asked for": serving.openapi_schema is not None,
        "rows not FastAPI's own": sum("_build_effective_context" in getattr(row, "__dict__", {}) for row in rows),
        "routers that keep builds": sum(route_table._KEPT in vars(router) for router in routers),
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
        with urllib.request.urlopen(f"{served.url}/openapi.json", timeout=60) as r:
            assert r.status == 200
        asked.touch()
        for _ in range(600):
            if answer.exists() or served.proc.poll() is not None:
                break
            time.sleep(0.05)
        assert json.loads(answer.read_text(encoding="utf-8")) == {
            "apps made": 1, "the one that serves": [True], "a first app was seen": True,
            "routes and routers": True, "its schema was asked for": True,
            "rows not FastAPI's own": 0, "routers that keep builds": 0,
        }
    finally:
        served.stop()


def test_of_two_apps_made_at_once_exactly_one_is_the_first(
    shares: bool, data_root: Path, second_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On an unknown FastAPI the second is left alone too."""
    _next_app_is_the_first(monkeypatch)
    together = threading.Barrier(2, timeout=60)
    hook = route_table.build_module_routes_once

    def at_once(app: FastAPI, **kwargs: Any) -> None:
        together.wait()
        hook(app, **kwargs)

    apps: list[Any] = [None, None]

    def make(n: int, root: Path) -> None:
        apps[n] = _app(root)

    threads = [threading.Thread(target=make, args=(n, root)) for n, root in enumerate((data_root, second_root))]
    with monkeypatch.context() as patch:  # undone before ``shares`` puts the hook back
        patch.setattr(route_table, "build_module_routes_once", at_once)
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert sorted(_is_plain(app) for app in apps) == [not shares, True]
    assert _table(apps[0], shares) == _table(apps[1], shares)


def test_no_route_of_one_app_leads_to_another(shares: bool, data_root: Path, second_root: Path) -> None:
    first, second = _app(data_root), _app(second_root)
    if not shares:  # how its routes hold an app is this FastAPI's affair: a write must stay in its own
        with TestClient(first) as one, TestClient(second) as two:
            assert one.post("/api/prefs", json={"values": {"whose": "first"}}).status_code == 200
            assert "whose" not in two.get("/api/prefs").json()["prefs"]
        assert _is_plain(first) and _is_plain(second)
        return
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


def _pop_route(router: Any) -> None:
    router.routes.pop()
    getattr(router, "_mark_routes_changed", lambda: None)()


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
    _pop_route(prefs.router)


@pytest.mark.usefixtures("_unusual_route")
def test_a_handed_out_route_shares_only_what_cannot_be_changed(
    shares: bool, data_root: Path, second_root: Path,
) -> None:
    first, second = _app(data_root), _app(second_root)
    if not shares:
        own = _app_built_by_fastapi(data_root)
        assert "/api/unusual" in own.openapi()["paths"]
        assert first.openapi() == second.openapi() == own.openapi()
        assert _answer(first, "/api/unusual") == _answer(second, "/api/unusual") == _answer(own, "/api/unusual")
        return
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
    shares: bool, data_root: Path, second_root: Path, monkeypatch: pytest.MonkeyPatch,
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
    if not shares:  # nothing is kept that could change: apps used one after another stay FastAPI's own
        schema = _app_built_by_fastapi(data_root).openapi()
        use(first)
        other = _app(second_root)
        other.dependency_overrides[deps.get_store] = _store_of(first)
        for app in (other, first, _app(second_root)):
            use(app)
            assert _is_plain(app) and app.openapi() == schema
        return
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


@pytest.mark.usefixtures("shares")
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


@pytest.mark.usefixtures("shares")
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


def test_the_locked_fastapi_is_a_known_one() -> None:
    """Of the lock, not of what is installed. Red when the lock is raised: route builds would stop being shared.

    Read the new version as route_table.KNOWN_FASTAPI says, then add it there."""
    [locked] = re.findall(r"^fastapi==(\S+)", LOCK.read_text(encoding="utf-8"), re.MULTILINE)
    assert locked in route_table.KNOWN_FASTAPI, "a FastAPI nobody read, see route_table.KNOWN_FASTAPI"


def test_a_later_app_builds_no_module_route_again(
    shares: bool, data_root: Path, second_root: Path, built: list[Build],
) -> None:
    """On an unknown FastAPI it does build them, by FastAPI's own code."""
    assert bool(route_table._differences()) is not shares
    with TestClient(_app(data_root)) as c:
        assert c.get("/api/no-such-route").status_code == 404
    second = _app(second_root)
    built.clear()
    with TestClient(second) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.get("/api/no-such-route").status_code == 404
    assert _is_plain(second) is not shares
    if shares:
        assert built and _of_module_routers(built) == []
    elif FASTAPI_KNOWN:
        assert len(_of_module_routers(built)) > 450


def test_the_first_requests_of_two_apps_at_once_build_each_route_once(
    shares: bool, data_root: Path, second_root: Path, built: list[Build],
) -> None:
    apps = _app(data_root), _app(second_root)
    if shares:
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
    if shares:
        expected = Counter(route.path for route in _module_routes(apps[0]))
        assert Counter(_of_module_routers(built)) == expected
    assert _table(apps[0], shares) == _table(apps[1], shares)


def test_no_module_router_holds_a_nested_router(data_root: Path) -> None:
    """Not about FastAPI's version: a nested router works, but its routes are built again for every app."""
    _app(data_root)
    nested = [route for router in _module_routers() for route in router.routes if hasattr(route, "original_router")]
    assert nested == [], "a nested router is not shared between apps: include it in server._register_routers instead"


def test_a_nested_router_is_built_for_each_app_and_keeps_its_overrides(shares: bool, built: list[Build]) -> None:
    def word() -> str:
        return "plain"

    outer = APIRouter()
    outer.include_router(_router(lambda value=Depends(word): value), prefix="/nested")
    first, second = _small_app(outer), _small_app(outer)
    first.dependency_overrides[word] = lambda: "one"
    built.clear()
    assert [_get(app, "/nested/x") for app in (first, second)] == ["one", "plain"]
    if shares:
        assert [build.path for build in built] == ["/nested/x", "/nested/x"]


def test_each_set_of_include_options_has_its_own_builds(shares: bool, built: list[Build]) -> None:
    router = _router(lambda: "x")
    for prefix, builds in (("/other", ["/other/x"]), ("", ["/x"]), ("", []), ("/other", [])):
        app = _small_app(router, prefix=prefix)
        built.clear()
        with TestClient(app) as c:
            assert c.get(f"{prefix}/x").json() == "x"
            assert c.get("/x" if prefix else "/other/x").status_code == 404
        if shares:
            assert [build.path for build in built] == builds


def _holding(app: FastAPI) -> Callable[..., str]:
    def of_one_app() -> str:
        return app.title

    return of_one_app


@pytest.mark.parametrize("option", ["dependencies", "callbacks", "responses", "generate_unique_id_function"])
def test_options_that_may_hold_an_app_are_not_kept(option: str, shares: bool, built: list[Build]) -> None:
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
        if shares:
            assert [build.path for build in built] == ["/x"]
    assert route_table._KEPT not in vars(router)


@pytest.mark.usefixtures("shares")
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
    shares: bool, change: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(lambda: "x", dependencies=[Depends(lambda: None)])
    assert _get(_small_app(router)) == "x"
    change(router.routes[0], monkeypatch)
    if not shares:
        _answers_as_fastapi(router, 418)
        return
    with TestClient(_small_app(router)) as c:
        assert c.get("/x").status_code == 418
    monkeypatch.undo()


class _Inner(BaseModel):
    b: int = 1
    c: int = 2


class _Outer(BaseModel):
    a: _Inner = _Inner()


def test_a_change_deep_inside_a_route_s_settings_is_seen(shares: bool) -> None:
    router = APIRouter()
    router.add_api_route(
        "/x", lambda: _Outer(), methods=["GET"], response_model=_Outer, response_model_include={"a": {"b"}},
        responses={404: {"description": "old"}}, openapi_extra={"x-notes": {"list": ["first"]}},
    )
    route: Any = router.routes[0]

    def answers() -> tuple[Any, Any]:
        app = _small_app(router)
        plain = _built_by_fastapi(router)
        got = _get(app), _get(app, "/openapi.json")
        assert got == (_get(plain), _get(plain, "/openapi.json"))
        return got

    seen = [answers()]
    route.responses[404]["model"] = _Refusal
    seen.append(answers())
    route.openapi_extra["x-notes"]["list"].append("second")
    seen.append(answers())
    route.openapi_extra["x-notes"]["list"][0] = "other"
    seen.append(answers())
    route.response_model_include["a"].add("c")
    seen.append(answers())
    if not (shares or FASTAPI_KNOWN):
        return  # equal to FastAPI's own each time; what an unknown version sees of such a change is its affair
    assert [body for body, _schema in seen] == [{"a": {"b": 1}}] * 4 + [{"a": {"b": 1, "c": 2}}]
    assert ["_Refusal" in schema["components"]["schemas"] for _body, schema in seen] == [False] + [True] * 4
    assert [schema["paths"]["/x"]["get"]["x-notes"]["list"] for _body, schema in seen] == [
        ["first"], ["first"], ["first", "second"], ["other", "second"], ["other", "second"]]


class _Refusal(BaseModel):
    detail: str


def test_a_router_s_own_defaults_changed_later_are_seen(shares: bool) -> None:
    router = _router(lambda: "x")
    assert _get(_small_app(router)) == "x"
    router.default_response_class = PlainTextResponse
    if not shares:
        _answers_as_fastapi(router, 200)
        return
    with TestClient(_small_app(router)) as c:
        assert c.get("/x").headers["content-type"].startswith("text/plain")


def test_a_removed_route_is_not_kept_alive(shares: bool) -> None:
    router = _router(lambda: "x")
    router.add_api_route("/temporary", lambda: "t", methods=["GET"])
    assert _get(_small_app(router), "/temporary") == "t"
    assert len(_kept(router)) == (2 if shares else 0)
    _pop_route(router)
    if not shares:
        _answers_as_fastapi(router, 404, path="/temporary")
        _answers_as_fastapi(router, "x")
        return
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


def _wrap_call_once(dependant: Any) -> None:
    """The same, but never on top of itself: an unknown FastAPI may give two apps one dependant."""
    if not isinstance(getattr(dependant, "call", None), _Wrapped):
        dependant.call = _Wrapped(dependant.call)


class _Wrapped:
    def __init__(self, call: Any) -> None:
        self.call = call
        functools.update_wrapper(self, call)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return f"<{self.call(*args, **kwargs)}>"


def _another_dependency(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    route.dependencies.append(Depends(lambda: None))


def _another_endpoint(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route, "endpoint", lambda: "x")


def _a_wrapper_below(route: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    get_dependant = getattr(dependencies_utils, "get_dependant", None)

    def wrapping_get_dependant(**kwargs: Any) -> Any:
        dependant = get_dependant(**kwargs)  # type: ignore[misc]
        _passing_through(dependant)
        return dependant

    if get_dependant is not None:  # an unknown FastAPI may do without
        monkeypatch.setattr(dependencies_utils, "get_dependant", wrapping_get_dependant)
    monkeypatch.setattr(route, "summary", "changed too, or the build before it is still right")


@pytest.mark.parametrize("change", [_another_dependency, _another_endpoint, _a_wrapper_below])
def test_a_route_that_cannot_be_kept_is_built_once_for_each_app(
    shares: bool, change: Callable[..., None], built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(lambda value=Depends(lambda: "x"): value)
    route: Any = router.routes[0]
    assert _get(_small_app(router)) == "x"
    if not shares:
        with monkeypatch.context() as patch:
            change(route, patch)
            _answers_as_fastapi(router, "x")
        _answers_as_fastapi(router, "x")
        return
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
    shares: bool, warm: bool, change: Callable[..., None], built: list[Build], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """On an unknown FastAPI the shared path is not entered, so there is no error to say."""
    router = _router(lambda: "x")
    router.add_api_route("/other", lambda: "other", methods=["GET"])
    route: Any = router.routes[0]
    if warm:
        assert _get(_small_app(router)) == "x"
    change(route, monkeypatch)
    caplog.set_level(logging.DEBUG, "sp.routes")
    if not shares:
        _answers_as_fastapi(router, "x")
        _answers_as_fastapi(router, "other", path="/other")
        assert [record for record in caplog.records if record.name == "sp.routes"] == []
        return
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


def test_only_the_death_of_its_own_route_drops_what_is_kept(shares: bool) -> None:
    router = _router(lambda: "x")
    assert _get(_small_app(router)) == "x"
    if not shares:
        assert route_table._KEPT not in vars(router)  # nothing to drop
        _answers_as_fastapi(router, "x")
        return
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
    shares: bool, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Own(routing.APIRoute):
        def get_route_handler(self) -> Any:  # its own, so nothing else tells the two classes apart
            return super().get_route_handler()

    monkeypatch.setattr(routing, "APIRoute", Own)
    router = _router(lambda: "x", route_class=Own)
    built.clear()
    assert [_get(_small_app(router)) for _ in range(3)] == ["x"] * 3
    assert _kept(router) == []
    if shares:
        assert [build.path for build in built] == ["/x"] * 3


def _being_built(route: Any) -> Any:
    """What a route's handler is made from: FastAPI's context for the app, or the route itself."""
    current = getattr(routing, "_effective_route_context_var", None)
    return (current.get() if current is not None else None) or route


def test_a_route_class_that_wraps_the_call_wraps_it_once_for_each_app(shares: bool) -> None:
    made_for: list[Any] = []

    class Wrapping(routing.APIRoute):
        def get_route_handler(self) -> Any:
            context = _being_built(self)
            made_for.append(context.dependency_overrides_provider)
            (_wrap_call if shares else _wrap_call_once)(context.dependant)
            return super().get_route_handler()

    def endpoint() -> str:
        return "x"

    router = _router(endpoint, route_class=Wrapping)
    if not shares:
        _answers_as_fastapi(router, "<x>")
        return
    made_for.clear()
    apps = [_small_app(router) for _ in range(3)]
    assert [_get(app) for app in apps] == ["<x>"] * 3
    assert made_for == apps  # one handler for each app, none for no app
    assert _kept(router) == []


def test_a_route_class_of_its_own_is_built_for_each_app(shares: bool, built: list[Build]) -> None:
    class Own(routing.APIRoute):
        pass

    router = _router(lambda: "x", route_class=Own)
    built.clear()
    assert [_get(_small_app(router)) for _ in range(2)] == ["x", "x"]
    assert _kept(router) == []
    if shares:
        assert [build.path for build in built] == ["/x", "/x"]


@pytest.mark.parametrize("where", ["class", "route", "get_request_handler"])
def test_an_integration_that_wraps_the_call_wraps_it_once_for_each_app(
    where: str, shares: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrap = _wrap_call if shares else _wrap_call_once
    def endpoint() -> str:
        return "x"

    router = _router(endpoint)
    route: Any = router.routes[0]
    made_for: list[Any] = []
    if where == "get_request_handler":
        _replace_name(monkeypatch, wrap)
    else:
        plain = routing.APIRoute.get_route_handler

        def wrapping(self: Any = route) -> Any:
            context = _being_built(self)
            made_for.append(context.dependency_overrides_provider)
            wrap(context.dependant)
            return plain(self)

        monkeypatch.setattr(routing.APIRoute if where == "class" else route, "get_route_handler", wrapping,
                            raising=False)
    if not shares:
        # A handler put on the route itself: an older FastAPI copies the route for each app without it.
        _answers_as_fastapi(router, "<x>")
        return
    apps = [_small_app(router) for _ in range(3)]
    assert [_get(app) for app in apps] == ["<x>"] * 3
    if where != "get_request_handler":
        # Known not to be shareable before a build, so no handler is made for no app.
        assert [app for app in made_for if app is None or app in apps] == apps
    assert _kept(router) == []


def _wrap_call_below(dependant: Any, wrap: Callable[[Any], None] = _wrap_call) -> None:
    for below in dependant.dependencies:
        wrap(below)


def _replace_name(monkeypatch: pytest.MonkeyPatch, wrap: Callable[[Any], None]) -> None:
    make: Any = getattr(routing, "get_request_handler", None)
    if make is None:  # an unknown FastAPI may do without: there is nothing to replace
        return

    def wrapping_make(dependant: Any, *args: Any, **kwargs: Any) -> Any:
        wrap(dependant)
        return make(dependant, *args, **kwargs)

    monkeypatch.setattr(routing, "get_request_handler", wrapping_make)


def _replace_code(monkeypatch: pytest.MonkeyPatch, wrap: Callable[[Any], None]) -> None:
    """The same function object with other code: no look at names or identities shows it."""
    make: Any = getattr(routing, "get_request_handler", None)
    if not isinstance(make, types.FunctionType) or make.__closure__:  # as above
        return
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
    shares: bool, earlier: str, warm: bool, replace: Callable[..., None], wrap: Callable[[Any], None], wrapped: str,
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
    assert _is_plain(before) is (earlier == "first of the process" or not shares)
    if warm:
        assert _get(before) == "x dep"
        assert _get(_small_app(router)) == "x dep"  # what is kept is built
    if not shares:
        def wrap_once(dependant: Any) -> None:
            if wrap is _wrap_call:
                _wrap_call_once(dependant)
            else:
                _wrap_call_below(dependant, _wrap_call_once)

        with monkeypatch.context() as patch:
            replace(patch, wrap_once)
            _answers_as_fastapi(router, wrapped)
        _answers_as_fastapi(router, "x dep")
        if warm:
            assert _get(before) == "x dep"
        return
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


def test_a_call_wrapped_while_the_route_is_built_is_not_kept(shares: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def word() -> str:
        return "dep"

    router = _router(lambda value=Depends(word): value)
    get_dependant: Any = getattr(dependencies_utils, "get_dependant", None)

    def wrapping_get_dependant(**kwargs: Any) -> Any:
        dependant = get_dependant(**kwargs)
        (_wrap_call if shares else _wrap_call_once)(dependant)
        return dependant

    if not shares:
        with monkeypatch.context() as patch:
            if get_dependant is not None:
                patch.setattr(dependencies_utils, "get_dependant", wrapping_get_dependant)
            _answers_as_fastapi(router, "<dep>")
        _answers_as_fastapi(router, "dep")
        return
    with monkeypatch.context() as patch:
        patch.setattr(dependencies_utils, "get_dependant", wrapping_get_dependant)  # as it calls itself, below
        assert [_get(_small_app(router)) for _ in range(2)] == ["<dep>"] * 2
        assert _kept(router) == []
    assert _get(_small_app(router)) == "dep"


def _as_version(monkeypatch: pytest.MonkeyPatch, version: str, *known: str) -> None:
    """The installed FastAPI under another number, and the numbers that count as read."""
    monkeypatch.setattr(fastapi, "__version__", version)
    monkeypatch.setattr(route_table, "KNOWN_FASTAPI", frozenset(known))


def test_an_unknown_version_builds_every_app_by_itself(
    installed: str, data_root: Path, second_root: Path, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version alone decides: whatever else is as it was read."""
    for router in _module_routers():
        monkeypatch.delitem(vars(router), route_table._KEPT, raising=False)
    known = route_table.KNOWN_FASTAPI
    _as_version(monkeypatch, UNKNOWN_VERSION, *known)
    assert f"version {UNKNOWN_VERSION}" in route_table._differences()
    _next_app_is_the_first(monkeypatch)
    schemas = []
    for root in (data_root, second_root, data_root):
        app = _app(root)
        built.clear()
        with TestClient(app) as c:
            assert c.get("/api/tasks").status_code == 200
            assert c.get("/api/no-such-route").status_code == 404
            schemas.append(c.get("/openapi.json").content)
        assert _is_plain(app)
        if installed == "fastapi-known":
            assert len(_of_module_routers(built)) > 450
    assert schemas == [schemas[0]] * 3
    assert not any(route_table._KEPT in vars(router) for router in _module_routers())


def test_a_version_said_to_be_known_shares_only_when_its_private_parts_are_as_read(
    installed: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as_version(monkeypatch, UNKNOWN_VERSION, UNKNOWN_VERSION)
    as_read = not route_table._differences()
    router = _router(lambda: "x")
    apps = [_small_app(router) for _ in range(2)]
    assert [_is_plain(app) for app in apps] == [not as_read] * 2
    if installed == "fastapi-known":
        assert as_read
        assert [_get(app) for app in apps] == ["x", "x"] and len(_kept(router)) == 1


def test_a_changed_private_class_under_a_known_version_builds_every_app_by_itself(
    installed: str, data_root: Path, built: list[Build], monkeypatch: pytest.MonkeyPatch,
) -> None:
    if installed == "fastapi-known":
        _table(_app(data_root))
        context: Any = routing._RouterIncludeContext
        known = context.__dataclass_fields__
        renamed = dataclasses.field()
        renamed.name = "added_upstream"
        renamed._field_type = known["prefix"]._field_type  # type: ignore[attr-defined]
        monkeypatch.setattr(context, "__dataclass_fields__", {**known, "added_upstream": renamed})
        assert route_table._differences() == ["_RouterIncludeContext.added_upstream is new"]
    else:  # its classes may be any: what was read of them is changed instead
        _as_version(monkeypatch, fastapi.__version__, fastapi.__version__)
        monkeypatch.setitem(route_table._KNOWN_FIELDS, "_RouterIncludeContext", frozenset({"no such field"}))
        assert route_table._differences()
    app = _app(data_root)
    assert _is_plain(app)
    built.clear()
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.get("/api/no-such-route").status_code == 404
    if installed == "fastapi-known":
        assert len(_of_module_routers(built)) > 450


@pytest.mark.parametrize("path", [*route_table._KNOWN_SYMBOLS, *route_table._BUILD_FUNCTIONS])
def test_a_missing_private_name_is_not_a_known_fastapi(
    path: str, installed: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as_version(monkeypatch, fastapi.__version__, fastapi.__version__)  # so that the version is no reason
    if installed == "fastapi-known":
        assert route_table._fastapi_matches()
    owner: Any = routing
    *parents, name = path.split(".")
    for parent in parents:
        owner = getattr(owner, parent, None)
    with monkeypatch.context() as patch:
        if name in getattr(owner, "__dict__", {}):
            patch.delattr(owner, name)
        assert not route_table._fastapi_matches()
        if not isinstance(route_table._PRIVATE, str):  # else the first name that was missing is all it says
            assert f"no fastapi.routing.{path}" in route_table._differences()


def test_every_function_a_build_goes_through_is_watched(installed: str) -> None:
    """Read from FastAPI's code: what fastapi.routing calls by name, from its two builders on."""
    if installed == "fastapi-unknown":
        assert not route_table._fastapi_matches()  # the list is another version's, and is not relied on
        return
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
    module: str, name: str, installed: str, data_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module is read anew where the name is gone, as at a server's start."""
    spec: Any = importlib.util.spec_from_file_location("backend.route_table_read_anew", route_table.__file__)
    anew: Any = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patch:
        if _internal(module, name) is not None:
            patch.delattr(f"{module}.{name}")
        spec.loader.exec_module(anew)
    assert anew._differences()
    if installed == "fastapi-known":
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
        patch.delattr(routing, "_EffectiveRouteContext", raising=False)
        app = _app(data_root)
    assert _is_plain(app)
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
