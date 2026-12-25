"""Libraries never import a router.

A router (backend/routers/*) answers HTTP: it reads the request, calls the
libraries and shapes the answer. A library (every other module under
backend/backend, server.py aside — it assembles the app) does the work and
may be called from a router, a hook, a thread or another library. When a
library reached into a router, the import cycle was dodged with an import
inside a function, and a change to an endpoint quietly changed #now, #done,
#undo or the smart timer. Fifteen such imports were moved out (the "Layers"
commits); this keeps the count at none. The allow-list is empty on purpose.

server.py counts as a router here: it imports every one, so a library that
imports it imports them all.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path, PurePosixPath

import pytest

from tests.source_scan import Guard, Source, offences, parsed_source, python_files, register

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "backend" / "backend"
ASSEMBLES_THE_APP = {"server.py"}
ALLOWED: set[tuple[str, str]] = set()


def _is_router(target: list[str]) -> bool:
    """``backend.routers…`` or ``backend.server``, as dotted parts."""
    return target[:2] in (["backend", "routers"], ["backend", "server"])


def _router_imports(source: Source, package: list[str]) -> list[tuple[int, str]]:
    """(line, what) for every import of a router in one library — top level
    or inside a function, absolute or relative, or by importlib/__import__.
    ``package`` is the library's own package as dotted parts (["backend"])."""
    out: list[tuple[int, str]] = []
    for node in source.nodes(ast.ImportFrom, ast.Import, ast.Call):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - (node.level - 1)] if node.level else []
            target = base + (node.module.split(".") if node.module else [])
            names = [a.name for a in node.names]
            if _is_router(target) or any(_is_router(target + [n]) for n in names):
                out.append((node.lineno, f"from {'.' * node.level}{node.module or ''} import {', '.join(names)}"))
        elif isinstance(node, ast.Import):
            for a in node.names:
                if _is_router(a.name.split(".")):
                    out.append((node.lineno, f"import {a.name}"))
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
            arg = node.args[0] if node.args else None
            if (name in ("import_module", "__import__") and isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str) and ("routers" in arg.value or arg.value.endswith("server"))):
                out.append((node.lineno, f"{name}({arg.value!r})"))
    return out


def _package_of(rel: PurePosixPath) -> list[str] | None:
    """The package of a library module as dotted parts, from its path inside
    backend/backend; None for a router and for the module that assembles the app."""
    if rel.parts[0] == "routers" or (len(rel.parts) == 1 and rel.name in ASSEMBLES_THE_APP):
        return None
    return ["backend", *rel.parts[:-1]]


def _library(rel: str) -> list[str] | None:
    """The same, from the path in the repository; None outside the package too."""
    path = PurePosixPath(rel)
    return _package_of(path.relative_to("backend/backend")) if path.is_relative_to("backend/backend") else None


def _offences(rel: str, source: Source) -> list[str]:
    return [f"{rel}:{line}: {what}" for line, what in sorted(_router_imports(source, _library(rel) or []))
            if (rel, what) not in ALLOWED]


register(Guard("test_no_library_imports_a_router", __name__, lambda rel: _library(rel) is not None, _offences))


def test_no_library_imports_a_router(request: pytest.FixtureRequest) -> None:
    found = offences("test_no_library_imports_a_router", REPO, request.session)
    assert found == [], "a library imports a router (move the code it needs into a library):\n" + "\n".join(found)


def test_importing_every_library_loads_no_router() -> None:
    """The same, at run time: import all the libraries in a fresh interpreter
    and no router module is loaded on the way."""
    import subprocess

    modules = [PurePosixPath(p.relative_to(PACKAGE).as_posix()) for p in python_files(PACKAGE)]
    names = ["backend." + ".".join(rel.with_suffix("").parts) for rel in modules if _package_of(rel) is not None]
    code = ("import importlib, sys\n"
            f"for n in {names!r}: importlib.import_module(n)\n"
            "print(sorted(m for m in sys.modules if m.startswith('backend.routers') or m == 'backend.server'))")
    done = subprocess.run([sys.executable, "-c", code], cwd=PACKAGE.parent, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]", done.stdout


def test_the_check_sees_every_spelling() -> None:
    sample = parsed_source(
        "from .routers.deps import a\n"                 # 1
        "from . import routers\n"                       # 2
        "import backend.routers.lenses\n"               # 3
        "def f():\n    from .routers import setup\n"    # 5
        "from backend import routers\n"                 # 6
        "from . import server\n"                        # 7
        "import importlib\nimportlib.import_module('backend.routers.x')\n"   # 9
        "__import__('backend.server')\n"                # 10
        "from .viewrows import attach_agent\n"          # fine
        "from backend import viewrows\n")
    assert sorted(line for line, _ in _router_imports(sample, ["backend"])) == [1, 2, 3, 5, 6, 7, 9, 10]
    # One package down, `..routers` is the routers package; `.routers` is not.
    nested = parsed_source("from ..routers.deps import a\nfrom .routers import b\n")
    assert [line for line, _ in _router_imports(nested, ["backend", "sub"])] == [1]


def test_an_import_alone_in_its_file_is_seen() -> None:
    """Each spelling in a source of its own: no other line helps it to be found."""
    for spelling in ("from . import server", "from .server import create_app", "import backend.server",
                     "import os, backend . server as s", "from backend import (  # the app\n    db,  # rows\n    server)",
                     "from backend import db, \\\n    server", "from . import routers", "from backend import \uff53erver",
                     "from backend import db as x\u0301, server", "from . import a\u00b7, server",
                     "from . import (db, # rows\r    server)",
                     "import importlib\nimportlib.import_module('backend.\\x73erver')", "__import__('backend.server')"):
        assert len(_router_imports(parsed_source(spelling + "\n"), ["backend"])) == 1, spelling


def test_the_text_filters_end_on_a_long_text(request, tmp_path: Path) -> None:
    """Sources on which the text filters the guards once had ran for seconds
    or never ended. There is no filter now: the scan ends on each of them, and
    still finds the import after them."""
    package = tmp_path / "backend" / "backend"
    package.mkdir(parents=True)
    hostile = {
        "comments": "#c\n" * 16000 + 'x = "!s"\n',
        "imports": "import os\n" * 5500,
        "names in comments": "# Path\n" * 7000 + "f()\n",
        "prefixes": "x = (" + 'b"" ' * 1200 + ")\ny = (" + 'u"" f"" r"" ' * 400 + ")\n",
        "russian": '"""import ' + "\u0436" * 5000 + ' ! server"""\n',
        "line ends": "# c\r\n" * 2000 + "# c\r" * 2000 + "x = 1\n",
    }
    for number, source in enumerate(hostile.values()):
        (package / f"m{number}.py").write_bytes((source + "from . import server\n").encode())
    found = offences("test_no_library_imports_a_router", tmp_path, request.session)
    assert [line.split(":")[0] for line in found] == [f"backend/backend/m{n}.py" for n in range(len(hostile))]


def test_a_file_saved_with_a_byte_order_mark_is_scanned(request, tmp_path: Path, monkeypatch) -> None:
    package = tmp_path / "backend" / "backend"
    package.mkdir(parents=True)
    (package / "lib.py").write_text("def f():\n    from . import routers\n", encoding="utf-8-sig")
    monkeypatch.setattr("tests.test_layers.REPO", tmp_path)
    with pytest.raises(AssertionError, match="lib.py:2: from . import routers"):
        test_no_library_imports_a_router(request)


def test_the_refusals_libraries_raise_keep_their_sentences() -> None:
    """integration_text and story_images refuse with ValueError (answered as
    422 with the sentence); the sentences are the ones the routes gave."""
    import base64

    from backend import integration_text as it
    from backend import limits, story_images
    with pytest.raises(ValueError, match=r"^\.claude/settings\.local\.json: `hooks\.Stop` is not a list$"):
        it._upsert_hooks('{"hooks": {"Stop": {}}}', "python3 x.py", data_root="/d")
    with pytest.raises(ValueError, match=r"^not valid JSON: "):
        it._upsert_json_key("{oops", "mcpServers", "sp", {})
    with pytest.raises(ValueError, match=r"^the file is not a JSON object$"):
        it._upsert_json_key("[1]", "mcpServers", "sp", {})
    big = base64.b64encode(b"x" * (limits.MAX_IMAGE_BYTES + 1)).decode()
    with pytest.raises(ValueError, match=rf"^image 1: image is over {limits.MAX_IMAGE_BYTES // (1024 * 1024)}MB$"):
        story_images.checked_image({"ext": "png", "data_base64": big}, "image 1")
