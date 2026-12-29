"""The module routers' built routes, shared by the apps of one process from the second one on.

FastAPI builds an included router's routes at an app's first request:
signatures, dependants, pydantic adapters, for every router up to the one
that matches. Slightly Parallel's routers are module objects, the same for
every app, so this work gives the same result each time. Here it is done once
and kept on the router.

A server has one app and would gain nothing, so the first app of a process is
left alone: all its routes are FastAPI's own and nothing is kept. Building once
begins with the second app, as in a run of tests.

What is kept is never handed out and never changed. Each app gets its own copy
of every route: its containers and its dependants down the whole tree
(``_own_copy``), and on that copy its own request handler and its own
``dependency_overrides``. Code that changes a route of one app, as an
integration that wraps each dependant's call does, changes that app's copy
only. The two share what is only read once built: the fields with their
settings and pydantic adapters, which are the cost, compiled paths, functions,
classes, constants.

A build is used again only for a plain ``APIRoute`` that has not changed
since, of a router included without dependencies, callbacks, responses or an
id function of its own, while FastAPI's own functions are in place. It knows
no app and does not keep a removed route alive. Everything else is built by
FastAPI for each app: websockets, subclasses of ``APIRoute`` and the routes of
a router nested in a router.

This reaches into FastAPI's private classes. When the version or those
classes are not the ones it was read against (``_differences``), nothing is
changed and nothing is kept. An error in the work here for a route has the
same end: FastAPI builds that route for that app, and nothing of it is kept.

Apart from that, ``names`` gives an address the name of the route it belongs
to, the same as a request's record has.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import logging
import threading
import weakref
from collections.abc import Callable
from typing import Any, NamedTuple

import fastapi
from fastapi import APIRouter, FastAPI, routing
from starlette.routing import Match

log = logging.getLogger("sp.routes")

# Before adding a version, read in fastapi/routing.py: _IncludedRouter
# (effective_candidates, _build_effective_context) and
# _EffectiveRouteContext.from_api_route, whose last step for_app repeats.
KNOWN_FASTAPI = frozenset({"0.142.2"})
_KNOWN_SYMBOLS = (
    "_IncludedRouter", "_RouterIncludeContext", "_EffectiveRouteContext", "_effective_route_context_var",
    "_IncludedRouter._build_effective_context", "_EffectiveRouteContext.from_api_route",
    "APIRoute", "APIRoute.get_route_handler",
)
# Every function fastapi.routing calls by name to build a route and its handler.
# One that was replaced since is an integration's: its routes are FastAPI's to build.
_BUILD_FUNCTIONS = (
    "_populate_api_route_state", "_build_dependant_with_parameterless_dependencies", "_get_body_field",
    "_get_flat_body_params", "_should_embed_body_fields", "get_dependant", "get_parameterless_sub_dependant",
    "create_model_field", "get_typed_return_annotation", "get_stream_item_type", "get_value_or_default",
    "is_body_allowed_for_status_code", "compile_path", "get_name", "_is_async_gen_callable", "_is_gen_callable",
    "_is_coroutine_callable", "lenient_issubclass", "get_request_handler", "request_response",
    "is_async_callable", "run_in_threadpool",
)
_KNOWN_FIELDS = {
    "_RouterIncludeContext": frozenset("""
        included_router prefix tags dependencies default_response_class responses callbacks deprecated
        include_in_schema generate_unique_id_function strict_content_type dependency_overrides_provider
    """.split()),
    "_EffectiveRouteContext": frozenset("""
        original_route starlette_route app frontend_prefix path endpoint stream_item_type response_model summary
        response_description deprecated operation_id response_model_include response_model_exclude
        response_model_by_alias response_model_exclude_unset response_model_exclude_defaults
        response_model_exclude_none include_in_schema response_class dependency_overrides_provider callbacks
        openapi_extra generate_unique_id_function strict_content_type tags responses name path_regex path_format
        param_convertors methods unique_id status_code response_field stream_item_field dependencies description
        response_fields dependant _embed_body_fields body_field is_sse_stream is_json_stream
    """.split()),
}


class _Private(NamedTuple):
    """What is taken from inside FastAPI, as it was when this module was imported."""

    default_placeholder: Any
    generate_unique_id: Any
    dependant: Any
    functions: tuple[tuple[Any, str, Any], ...]  # where each is looked up, its name, itself


def _read_private() -> _Private | str:
    """FastAPI's internals, or what is missing: a FastAPI without them must not stop the server."""
    try:
        from fastapi.datastructures import DefaultPlaceholder
        from fastapi.dependencies.models import Dependant
        from fastapi.utils import generate_unique_id

        functions = tuple(_looked_up(path) for path in (*_KNOWN_SYMBOLS, *_BUILD_FUNCTIONS))
        return _Private(DefaultPlaceholder, generate_unique_id, Dependant, functions)
    except Exception as exc:  # noqa: BLE001 — whatever another FastAPI does here, the server starts
        return f"{type(exc).__name__}: {exc}"


def _looked_up(path: str) -> tuple[Any, str, Any]:
    """A name of fastapi.routing, or of a class there: the namespace that holds it, live, the name, the object."""
    *owner, name = path.split(".")
    held = vars(getattr(routing, owner[0]) if owner else routing)
    if name not in held:
        raise AttributeError(f"no fastapi.routing.{path}")
    return held, name, held[name]


_PRIVATE = _read_private()
_first_app_lock = threading.Lock()
_seen_first_app = False
_KEPT = "sp_built_routes"  # the attribute of a router that holds its _BuiltRoutes, by include options


def build_module_routes_once(app: FastAPI, *, own_routers: tuple[APIRouter, ...]) -> None:
    """Let ``app``, unless it is the first of the process, take its included routers' routes already built.

    ``own_routers`` were made for this app alone and stay FastAPI's. The order
    and the rows of the app's table do not change; a route is still copied
    into the app only when a request or the OpenAPI page first needs it."""
    if _is_first_app() or not _fastapi_matches():
        return
    for row in app.router.routes:
        if not isinstance(row, routing._IncludedRouter) or any(row.original_router is own for own in own_routers):
            continue
        no_app = dataclasses.replace(row.include_context, dependency_overrides_provider=None)
        if not _cacheable_context(no_app):
            continue
        slots = vars(row.original_router).setdefault(_KEPT, {})
        key = _options_key(no_app)
        if key not in slots:
            slots.setdefault(key, _BuiltRoutes(no_app))
        row._build_effective_context = functools.partial(slots[key].for_app, row)


def api_routes(app: FastAPI) -> list[routing.APIRoute]:
    """Every APIRoute of the app in the order FastAPI tries them. Included
    routers are walked in place; none is included with a prefix."""
    out: list[routing.APIRoute] = []

    def walk(rows: Any) -> None:
        for row in rows:
            if isinstance(row, routing.APIRoute):
                out.append(row)
            elif hasattr(row, "original_router"):
                walk(row.original_router.routes)
            elif hasattr(row, "routes"):
                walk(row.routes)

    walk(app.routes)
    return out


def names(app: FastAPI) -> Callable[[str], str]:
    """The name of the route an address of the API belongs to, or "other": never the
    address itself. The method is not asked, and an address written out goes before a pattern.

    A request's own record says "(unmatched)" where the server found no route for it. "other" is
    wider, and so another word: a page counted an address this server has no route for, or a row
    named more routes than it may. A page sends its addresses with the ids folded to ``:id``
    (``routeOf`` in termRules.ts), which is a segment as any other and so fits a ``{name}``:
    folded in another way, they would all be "other"."""
    known = getattr(app.state, "api_route_names", None)
    if known is None:
        known = app.state.api_route_names = _names(api_routes(app))
    return known


def _names(routes: list[routing.APIRoute]) -> Callable[[str], str]:
    tried = sorted((r for r in routes if r.path.startswith("/api/")), key=lambda r: "{" in r.path)

    @functools.lru_cache(maxsize=1024)
    def name(address: str) -> str:
        scope = {"type": "http", "method": "GET", "path": address, "root_path": "", "headers": []}
        return next((r.path for r in tried if r.matches(scope)[0] is not Match.NONE), "other")

    return name


def _is_first_app() -> bool:
    """True for one call in the process, the first."""
    global _seen_first_app
    with _first_app_lock:
        first, _seen_first_app = not _seen_first_app, True
    return first


def _fastapi_matches() -> bool:
    return not _differences()


def _differences() -> list[str]:
    """How this FastAPI differs from one that was read, by name; empty when it does not."""
    found = [] if fastapi.__version__ in KNOWN_FASTAPI else [f"version {fastapi.__version__}"]
    if isinstance(_PRIVATE, str):
        return [*found, _PRIVATE]
    for path in (*_KNOWN_SYMBOLS, *_BUILD_FUNCTIONS):
        try:
            _looked_up(path)
        except AttributeError:
            found.append(f"no fastapi.routing.{path}")
    for name, known in _KNOWN_FIELDS.items():
        cls = getattr(routing, name, None)
        fields = {field.name for field in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
        found += [f"{name}.{field} is {'new' if field in fields else 'gone'}" for field in sorted(fields ^ known)]
    return found


def _private() -> _Private:
    assert not isinstance(_PRIVATE, str), _PRIVATE  # nothing is kept then: see _differences
    return _PRIVATE


def _cacheable_context(no_app: Any) -> bool:
    """Whether the include options hold nothing that could belong to one app."""
    unique_id: Any = no_app.generate_unique_id_function
    standard = _private()
    return (
        not no_app.dependencies and not no_app.callbacks and not no_app.responses
        and type(unique_id) is standard.default_placeholder and unique_id.value is standard.generate_unique_id
    )


def _options_key(no_app: Any) -> tuple[Any, ...]:
    options: tuple[Any, ...] = (
        no_app.prefix, tuple(no_app.tags), no_app.default_response_class, no_app.deprecated,
        no_app.include_in_schema, no_app.strict_content_type,
    )
    # A DefaultPlaceholder has no hash.
    placeholder = _private().default_placeholder
    return tuple(("default", x.value) if isinstance(x, placeholder) else ("given", x) for x in options)


class _BuiltRoutes:
    """One router's routes under one set of include options, built by FastAPI's own code for no app."""

    def __init__(self, no_app: Any) -> None:
        self.row = routing._IncludedRouter(no_app.included_router, no_app)
        self._lock = threading.Lock()
        # By id, for a Route has no hash: the route, weakly; what it was when built; the build.
        self._built: dict[int, tuple[weakref.ref[Any], dict[str, Any], Any]] = {}

    def for_app(self, row: Any, route: Any) -> Any:
        """What ``row._build_effective_context(route)`` answers."""
        try:
            own = self._own_route(row, route) if _shareable(route) else None
        except Exception as exc:  # noqa: BLE001 — at worst a route is as without this module
            log.debug("route %s is left to FastAPI: %s", getattr(route, "path", ""), type(exc).__name__)
            self._built.pop(id(route), None)
            own = None
        return type(row)._build_effective_context(row, route) if own is None else own

    def _own_route(self, row: Any, route: Any) -> Any:
        built, kept = self._build(route)
        own = _own_copy(built) if kept else built
        own.original_route = route
        own.dependency_overrides_provider = row.include_context.dependency_overrides_provider
        # The handler closes over the app's overrides and dependants: made anew, as from_api_route does.
        token = routing._effective_route_context_var.set(own)
        try:
            own.app = routing.request_response(route.get_route_handler())
        finally:
            routing._effective_route_context_var.reset(token)
        return own

    def _build(self, route: Any) -> tuple[Any, bool]:
        """The route as built, and whether it is kept: only then does another app get it too."""
        with self._lock:
            now = self._state(route)
            kept = self._built.get(id(route))
            if kept is not None and kept[0]() is route and _same(now, kept[1]):
                return kept[2], True
            now = _containers_copied(now)
            # Built for a stand-in that makes no handler: whatever makes one never sees what is kept.
            stand_in = copy.copy(route)
            stand_in.get_route_handler = _no_handler
            built: Any = self.row._build_effective_context(stand_in)
            if _calls(built.dependant) != _calls(route.dependant):
                # Wrapped below what _shareable sees, or not what the route was made with. It serves
                # this app alone; the next one tries again, so a route put back is shared again.
                self._built.pop(id(route), None)
                return built, False
            built = dataclasses.replace(built, original_route=None, app=None)
            self._built[id(route)] = (weakref.ref(route, functools.partial(self._drop, id(route))), now, built)
            return built, True

    def _drop(self, route_id: int, ref: Any) -> None:
        # Without the lock: the collector may call this inside _build. Another route may have the id by now.
        kept = self._built.get(route_id)
        if kept is not None and kept[0] is ref:
            self._built.pop(route_id, None)

    def _state(self, route: Any) -> dict[str, Any]:
        """All a build reads: every attribute of the route, and the router's own defaults."""
        router = self.row.original_router
        return {
            **vars(route),
            "router.default_response_class": router.default_response_class,
            "router.generate_unique_id_function": router.generate_unique_id_function,
            "router.strict_content_type": router.strict_content_type,
        }


def _no_handler() -> Any:
    return _no_handler


def _shareable(route: Any) -> bool:
    """A plain APIRoute, while FastAPI's functions are its own: another one may do its work for each app."""
    return (
        type(route) is routing.APIRoute
        and "get_route_handler" not in vars(route)
        and all(held.get(name) is function for held, name, function in _private().functions)
    )


_CONTAINERS = frozenset({dict, list, tuple, set, frozenset})


def _containers_copied(value: Any) -> Any:
    """The value with every container in it copied, at any depth, around the same leaves."""
    kind = type(value)
    if kind is dict:
        return {key: _containers_copied(item) if type(item) in _CONTAINERS else item for key, item in value.items()}
    if kind in (list, tuple):
        return kind([_containers_copied(item) if type(item) in _CONTAINERS else item for item in value])
    return kind(value) if kind in (set, frozenset) else value


def _same(now: Any, then: Any) -> bool:
    """Whether two values are the same objects in the same containers, at any depth."""
    kind = type(now)
    if kind not in _CONTAINERS:
        return now is then
    if kind is not type(then) or len(now) != len(then):
        return False
    if kind is dict:
        return all(
            key == key_then and (item is item_then if type(item) not in _CONTAINERS else _same(item, item_then))
            for (key, item), (key_then, item_then) in zip(now.items(), then.items(), strict=True)
        )
    if kind in (list, tuple):
        return all(_same(item, item_then) for item, item_then in zip(now, then, strict=True))
    return now == then


def _calls(dependant: Any) -> list[Any]:
    """The call of a dependant and of each one under it, in order."""
    return [dependant.call, *(call for below in dependant.dependencies for call in _calls(below))]


def _own_copy(built: Any) -> Any:
    """A copy of a kept route with containers and dependants of its own."""
    own = object.__new__(type(built))
    dependant, copies = _private().dependant, {}
    vars(own).update({name: _own(value, dependant, copies) for name, value in vars(built).items()})
    return own


def _own(value: Any, dependant: Any, copies: dict[int, Any]) -> Any:
    kind = type(value)
    if kind is dict:
        return {key: _own(item, dependant, copies) for key, item in value.items()}
    if kind is list or kind is tuple:
        return kind([_own(item, dependant, copies) for item in value])
    if kind is set or kind is frozenset:
        return kind(value)
    if kind is not dependant:
        return value
    own = copies.get(id(value))
    if own is None:
        own = copies[id(value)] = object.__new__(kind)
        for name in kind.__slots__:
            setattr(own, name, _own(getattr(value, name), dependant, copies))
    return own
