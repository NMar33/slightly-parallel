"""A create for a project that does not exist, and a repost that is not a
repeat (tk_103fef81).

* A generic lens create, or an architecture form, naming a project that
  does not exist is refused with 422 and the reason. It used to be written
  under a project no page lists.
* A repost that mints the same id with a different body is refused with
  409 and the fields that differ. It used to answer 200 ``existing``, so
  the writer took the write for landed while the stored entry kept the old
  text.
* An identical repost stays 200 ``existing: true``, and so does one that
  differs only in what the server stamps (who, when, session).

The lenses are walked from the registry: every lens the generic create
route serves, so a lens added tomorrow is walked too.
"""

from __future__ import annotations

import csv
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.csvio import append_row, read_rows
from backend import entitylib
from backend.db import ViewStore
from backend.docs_md import read_detail
from backend.entities import ENTITIES
from backend.refusals import Refused
from backend.routers.scans import _SCAN_COLUMNS
from backend.routers.lenses import _OWN_ROUTES, ROUTE_BASES
from backend.server import create_app
from tests.test_mcp import _text, live_api, mcp  # noqa: F401 — the fixtures

GENERIC = sorted(n for n in ENTITIES if "create" not in _OWN_ROUTES.get(n, set()))
#: Lenses whose text a repost does not compare (entitylib).
TEXT_NOT_COMPARED = getattr(entitylib, "TEXT_NOT_COMPARED", frozenset())


def _body(lens: str, project: str = "ALPHA") -> dict:
    """The operator's create (no agent: no lens's agent gate in the way)."""
    ent = ENTITIES[lens]
    body = {"created_date": "2608-10", "created_time": "09:00",
            ent.headline_field: f"A {lens} entry", "l2": "What it says."}
    if "project" in ent.columns:
        body["project"] = project
    return body


def _path(lens: str) -> str:
    return f"/api/{ROUTE_BASES[lens]}"


def _detail(r) -> str:
    return str(r.json().get("detail"))


def test_the_walk_covers_the_generic_lenses() -> None:
    assert "decision" in GENERIC and "vision" in GENERIC
    assert "task" not in GENERIC and "architecture" not in GENERIC


@pytest.mark.parametrize("lens", [n for n in GENERIC if "project" in ENTITIES[n].columns])
def test_an_unknown_project_is_refused_with_422(client: TestClient, data_root: Path, lens: str) -> None:
    r = client.post(_path(lens), json=_body(lens, project="NO-SUCH-PROJECT"))
    assert r.status_code == 422, f"{lens}: {r.status_code} {r.text[:300]}"
    assert "NO-SUCH-PROJECT" in _detail(r) and "project" in _detail(r)
    assert not (data_root / "projects" / "NO-SUCH-PROJECT").exists()
    rows = read_rows(data_root / ENTITIES[lens].csv)
    assert not [row for row in rows if row.get("project") == "NO-SUCH-PROJECT"], lens


@pytest.mark.parametrize("lens", GENERIC)
def test_an_identical_repost_is_200_existing(client: TestClient, lens: str) -> None:
    first = client.post(_path(lens), json=_body(lens))
    assert first.status_code == 201, f"{lens}: {first.text[:300]}"
    again = client.post(_path(lens), json=_body(lens))
    assert again.status_code == 200, f"{lens}: {again.status_code} {again.text[:300]}"
    assert again.json()["existing"] is True
    assert again.json()["metadata"]["id"] == first.json()["metadata"]["id"]


@pytest.mark.parametrize("lens", [n for n in GENERIC if n not in TEXT_NOT_COMPARED])
def test_a_repost_with_other_text_is_refused_with_409(client: TestClient, lens: str) -> None:
    first = client.post(_path(lens), json=_body(lens))
    assert first.status_code == 201, f"{lens}: {first.text[:300]}"
    eid = first.json()["metadata"]["id"]
    r = client.post(_path(lens), json={**_body(lens), "l2": "Something else."})
    assert r.status_code == 409, f"{lens}: {r.status_code} {r.text[:300]}"
    assert eid in _detail(r) and "l2" in _detail(r)
    # The stored entry is the first one, untouched: the first body is still a repeat.
    again = client.post(_path(lens), json=_body(lens))
    assert again.status_code == 200 and again.json()["existing"] is True, f"{lens}: {again.text[:300]}"


@pytest.mark.parametrize("lens", [n for n in GENERIC if "tags" in ENTITIES[n].columns])
def test_a_repost_with_another_column_value_is_refused_with_409(client: TestClient, lens: str) -> None:
    assert client.post(_path(lens), json={**_body(lens), "tags": "one"}).status_code == 201
    r = client.post(_path(lens), json={**_body(lens), "tags": "two"})
    assert r.status_code == 409, f"{lens}: {r.status_code} {r.text[:300]}"
    assert "tags" in _detail(r)


@pytest.mark.parametrize("lens", GENERIC)
def test_a_repost_differing_only_in_a_stamped_field_stays_200(client: TestClient, lens: str) -> None:
    assert client.post(_path(lens), json=_body(lens)).status_code == 201
    body = {**_body(lens), "actor": "operator"}
    if "session_id" in ENTITIES[lens].columns and "session_id" not in ENTITIES[lens].id_fields:
        body["session_id"] = "another-session"
    again = client.post(_path(lens), json=body)
    assert again.status_code == 200, f"{lens}: {again.status_code} {again.text[:300]}"
    assert again.json()["existing"] is True


def test_a_repost_that_leaves_a_field_out_is_a_repeat(client: TestClient) -> None:
    """Only what the repost sends is compared: a retry that sends less is
    not a different entry."""
    full = {**_body("decision"), "rationale": "Because."}
    assert client.post(_path("decision"), json=full).status_code == 201
    r = client.post(_path("decision"), json=_body("decision"))
    assert r.status_code == 200 and r.json()["existing"] is True


def test_same_id_concurrent_create_keeps_the_row_winners_document(data_root: Path, monkeypatch) -> None:
    store = ViewStore(data_root)
    ent = ENTITIES["decision"]
    first = {**_body("decision"), "l2": "First rationale."}
    second = {**first, "l2": "Different rationale."}
    eid = entitylib.mint_id(ent, first)
    stale, committed = threading.Event(), threading.Event()
    lookup = store.query_one

    def query(sql, params=()):
        got = lookup(sql, params)
        if (threading.current_thread().name.startswith("losing-create") and params == (eid,)
                and not stale.is_set()):
            assert got is None
            stale.set()
            assert committed.wait(timeout=10)
        return got

    monkeypatch.setattr(store, "query_one", query)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="losing-create") as pool:
        loser = pool.submit(entitylib.create_entity, store, ent, second, strict=True)
        try:
            assert stale.wait(timeout=10)
            winner = entitylib.create_entity(store, ent, first, strict=True)
        finally:
            committed.set()
        assert winner["l2"] == "First rationale." and not winner.get("existing")
        with pytest.raises(Refused) as refused:
            loser.result(timeout=10)
        assert refused.value.status_code == 409
    assert len([row for row in read_rows(data_root / ent.csv) if row.get("id") == eid]) == 1
    assert read_detail(data_root, winner["metadata"]["md_ref"])[0] == "First rationale."


def test_a_failed_document_publish_rolls_back_only_its_row_and_can_retry(data_root: Path, monkeypatch) -> None:
    """The current CSV header survives rollback byte-for-byte with prior rows.

    A legacy header can still migrate before the append starts.
    """
    store = ViewStore(data_root)
    ent = ENTITIES["decision"]
    prior = entitylib.create_entity(store, ent, {**_body("decision"), ent.headline_field: "The prior writer"}, strict=True)
    path = data_root / ent.csv
    before = path.read_bytes()
    body = _body("decision")
    eid = entitylib.mint_id(ent, body)

    def fail_publish(*args, **kwargs):
        assert eid in {row["id"] for row in read_rows(path)}
        raise OSError("Cannot publish document")

    with monkeypatch.context() as patch:
        patch.setattr(entitylib, "atomic_write", fail_publish)
        with pytest.raises(OSError, match="Cannot publish document"):
            entitylib.create_entity(store, ent, dict(body), strict=True)
    assert path.read_bytes() == before
    assert read_detail(data_root, prior["metadata"]["md_ref"])[0] == "What it says."
    retried = entitylib.create_entity(store, ent, dict(body), strict=True)
    assert not retried.get("existing") and retried["metadata"]["id"] == eid


# ---------------------------------------------------------------------------
# The architecture form
# ---------------------------------------------------------------------------

GROUPS = ("does", "owes", "runs", "stores", "talks", "built with", "faces", "holds")


@pytest.fixture()
def arch(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("def main():\n    pass\n", encoding="utf-8")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with open(root / "integrations.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["project", "path", "created_date"])
        w.writerow(["alpha", str(repo), "2608-28"])
    append_row(root / "scans.csv", _SCAN_COLUMNS, {"id": "sn_test", "project": "alpha",
               "created_date": "2608-28", "created_time": "10:00", "l1": "Scan"})
    with TestClient(create_app(data_root=root, watch=False)) as c:
        yield c


def _form(**over) -> dict:
    body = {
        "created_date": "2608-28", "created_time": "10:01", "project": "alpha",
        "agent_id": "cc-a", "trigger_id": "sn_test",
        "checked": [g for g in GROUPS if g != "does"],
        "changes": [{
            "op": "add", "type": "feature", "name": "rate-limited requests",
            "path": ["app/main.py"], "surface": "api",
            "note": "429 with Retry-After per token",
        }],
    }
    body.update(over)
    return body


def _change(**over) -> list[dict]:
    return [{**_form()["changes"][0], **over}]


def test_architecture_form_for_an_unknown_project_is_422(arch: TestClient) -> None:
    r = arch.post("/api/architecture", json=_form(project="no-such-project"))
    assert r.status_code == 422, r.text
    assert "no-such-project" in _detail(r) and "project" in _detail(r)


def test_architecture_identical_repost_is_200_existing(arch: TestClient) -> None:
    assert arch.post("/api/architecture", json=_form()).status_code == 201
    again = arch.post("/api/architecture", json=_form())
    assert again.status_code == 200, again.text
    assert again.json()["existing"] is True
    # Who wrote it, said again: nothing differs that the client owns.
    same = arch.post("/api/architecture", json=_form(actor="operator"))
    assert same.status_code == 200 and same.json()["existing"] is True


@pytest.mark.parametrize("over", [
    {"note": "a different note"},
    {"surface": "page"},
    {"path": ["app/main.py", "app"]},
])
def test_architecture_repost_with_a_different_change_is_409(arch: TestClient, over: dict) -> None:
    first = arch.post("/api/architecture", json=_form())
    assert first.status_code == 201
    r = arch.post("/api/architecture", json=_form(created_time="10:05", changes=_change(**over)))
    assert r.status_code == 409, r.text
    assert first.json()["ids"][0] in _detail(r)
    assert "rate-limited requests" in _detail(r)
    # Nothing of the refused form was written, its receipt neither.
    rows = arch.get("/api/architecture").json()["architecture"]
    assert len(rows) == 2


def test_architecture_repost_differing_in_stamped_fields_is_not_refused(arch: TestClient) -> None:
    assert arch.post("/api/architecture", json=_form()).status_code == 201
    r = arch.post("/api/architecture", json=_form(created_time="10:05", agent_id="cc-b"))
    # The change row is the same one (skipped); a new receipt is written.
    assert r.status_code == 201, r.text
    assert r.json()["skipped"] == 1 and r.json()["posted"] == 1


# ---------------------------------------------------------------------------
# The MCP path: write_entry posts to the same route, the refusal comes back
# ---------------------------------------------------------------------------


def _start(client) -> None:
    client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "t", "version": "0"}})


def _write(client, **args) -> dict:
    return client.request("tools/call", {"name": "write_entry", "arguments": args})


def test_mcp_write_entry_for_an_unknown_project_is_refused(mcp) -> None:  # noqa: F811
    client, _base, root = mcp
    _start(client)
    reply = _write(client, lens="decision", project="no-such-project",
                   fields={"decision": "A lost decision", "why": "No project holds it."})
    assert reply["result"]["isError"] is True, _text(reply)
    assert "no-such-project" in _text(reply)
    assert not (root / "projects" / "no-such-project").exists()


def test_mcp_write_entry_repost_with_other_text_is_refused(mcp) -> None:  # noqa: F811
    """The stamp sets the minute: two calls in one minute are one id."""
    import json

    client, _base, _root = mcp
    _start(client)
    for attempt in range(2):
        head = f"One decision, said twice {attempt}"
        first = _write(client, lens="decision", fields={"decision": head, "why": "First words."})
        assert first["result"]["isError"] is False, _text(first)
        same = _write(client, lens="decision", fields={"decision": head, "why": "First words."})
        other = _write(client, lens="decision", fields={"decision": head, "why": "Other words."})
        made = json.loads(_text(first))["metadata"]
        if not same["result"]["isError"] and json.loads(_text(same))["metadata"]["id"] != made["id"]:
            continue    # the minute turned between the calls: try once more
        assert same["result"]["isError"] is False, _text(same)
        assert json.loads(_text(same))["existing"] is True
        assert other["result"]["isError"] is True, _text(other)
        assert made["id"] in _text(other)
        return
    pytest.fail("the minute turned on both attempts")


# ---------------------------------------------------------------------------
# Round 2 (critic-b): a stamp is never compared, also where the row keeps no
# document place; a form's change fields are compared as sent, empty included
# ---------------------------------------------------------------------------

#: The stamps a client may send that are not part of the lens's id.
_STAMPS = {"created_date": "2608-11", "created_time": "09:01", "session_id": "another-session"}


def _id_fields(lens: str) -> tuple[str, ...]:
    ent = ENTITIES[lens]
    return ent.id_fields or ("created_date", "created_time", "project", "agent_id", ent.headline_field)


def _stamp_cases(lenses: list[str]) -> list[tuple[str, str]]:
    """(lens, stamp) pairs where the stamp is outside the lens's id. A stamp
    inside the id (most lenses mint theirs from created_date/created_time)
    makes another value another entry, not a repost, so that pair is never
    built: it has nothing to test, and a skip would fail check_skips."""
    return [(lens, stamp) for lens in lenses for stamp in sorted(_STAMPS) if stamp not in _id_fields(lens)]


def test_a_prompt_run_differing_only_in_its_time_is_a_repeat(client: TestClient) -> None:
    body = {"prompt_id": "pm_1", "session_id": "s-1", "turn": "3", "note": "Rated",
            "l2": "What it says.", "created_date": "2608-10", "created_time": "09:00"}
    assert client.post("/api/prompt-runs", json=body).status_code == 201
    again = client.post("/api/prompt-runs", json={**body, "created_time": "09:01"})
    assert again.status_code == 200, again.text
    assert again.json()["existing"] is True


@pytest.mark.parametrize(("lens", "stamp"),
                         _stamp_cases([n for n in GENERIC if "md_ref" not in ENTITIES[n].columns]))
def test_a_lens_without_a_document_place_never_compares_a_stamp(
        client: TestClient, lens: str, stamp: str) -> None:
    body = {**_body(lens), "prompt_id": "pm_1", "session_id": "s-1", "turn": "3"}
    assert client.post(_path(lens), json=body).status_code == 201
    again = client.post(_path(lens), json={**body, stamp: _STAMPS[stamp]})
    assert again.status_code == 200, f"{lens} {stamp}: {again.status_code} {again.text[:300]}"
    assert again.json()["existing"] is True


@pytest.mark.parametrize(("lens", "stamp"), _stamp_cases(GENERIC))
def test_no_lens_compares_a_stamp_outside_its_id(client: TestClient, lens: str, stamp: str) -> None:
    assert client.post(_path(lens), json=_body(lens)).status_code == 201
    again = client.post(_path(lens), json={**_body(lens), stamp: _STAMPS[stamp]})
    assert again.status_code == 200, f"{lens} {stamp}: {again.status_code} {again.text[:300]}"


def _full_change(**over) -> list[dict]:
    return _change(**{"task": "tk_00000001", "decision": "dc_00000001", "endpoint": "/api/x", **over})


@pytest.mark.parametrize("field", ["note", "task", "decision", "surface", "endpoint"])
def test_a_form_field_set_to_empty_is_a_difference(arch: TestClient, field: str) -> None:
    first = arch.post("/api/architecture", json=_form(changes=_full_change()))
    assert first.status_code == 201, first.text
    r = arch.post("/api/architecture", json=_form(created_time="10:05", changes=_full_change(**{field: ""})))
    assert r.status_code == 409, f"{field}: {r.status_code} {r.text}"
    assert first.json()["ids"][0] in _detail(r)
    # Nothing written: the first form's change and receipt only.
    assert len(arch.get("/api/architecture").json()["architecture"]) == 2


def test_a_form_row_identical_but_for_the_form_time_is_skipped(arch: TestClient) -> None:
    assert arch.post("/api/architecture", json=_form(changes=_full_change())).status_code == 201
    same = arch.post("/api/architecture", json=_form(changes=_full_change()))
    assert same.status_code == 200 and same.json()["existing"] is True
    later = arch.post("/api/architecture", json=_form(created_time="10:05", changes=_full_change()))
    # The change row is the one already written; the receipt is the new form's.
    assert later.status_code == 201, later.text
    assert later.json()["skipped"] == 1 and later.json()["posted"] == 1


def test_two_forms_at_once_with_one_change_said_two_ways(arch: TestClient, monkeypatch) -> None:
    """critic-b's barrier: both posts read the ledger before either writes.
    The look and the writes are one locked step, so one form lands (201)
    and the other is refused (409) with nothing of it written."""
    import threading

    from backend.routers import architecture

    barrier = threading.Barrier(2)
    real = architecture.read_rows

    def held(path):
        rows = real(path)
        try:
            barrier.wait(timeout=1.5)    # the other post reads too, if it can
        except threading.BrokenBarrierError:
            pass
        return rows

    monkeypatch.setattr(architecture, "read_rows", held)
    answers: list[int] = []

    def post(note: str, at: str) -> None:
        r = arch.post("/api/architecture", json=_form(created_time=at, changes=_change(note=note)))
        answers.append(r.status_code)

    threads = [threading.Thread(target=post, args=("one way", "10:01")),
               threading.Thread(target=post, args=("another way", "10:02"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert sorted(answers) == [201, 409], answers
    rows = arch.get("/api/architecture").json()["architecture"]
    assert len([r for r in rows if r["op"] == "check"]) == 1, rows
    assert len([r for r in rows if r["op"] != "check"]) == 1, rows


# ---------------------------------------------------------------------------
# Round 3 (critic-b): the code checked is the code stored; a prompt's rating
# keeps its text too
# ---------------------------------------------------------------------------


_PROJECTED = [n for n in GENERIC if "project" in ENTITIES[n].columns]
_PADS = {"leading": " ALPHA", "trailing": "ALPHA ", "both": "  ALPHA \t"}


@pytest.mark.parametrize("lens", _PROJECTED)
@pytest.mark.parametrize("pad", sorted(_PADS))
def test_a_padded_project_code_is_stored_as_the_code(
        client: TestClient, data_root: Path, lens: str, pad: str) -> None:
    r = client.post(_path(lens), json=_body(lens, project=_PADS[pad]))
    assert r.status_code == 201, f"{lens}: {r.status_code} {r.text[:300]}"
    assert r.json()["metadata"]["project"] == "ALPHA"
    eid = r.json()["metadata"]["id"]
    rows = read_rows(data_root / ENTITIES[lens].csv)
    assert [row["project"] for row in rows if row.get("id") == eid] == ["ALPHA"], lens
    # The same entry sent with the plain code is the same entry.
    again = client.post(_path(lens), json=_body(lens))
    assert again.status_code == 200 and again.json()["metadata"]["id"] == eid, f"{lens}: {again.text[:300]}"


def _folds_case(folder: Path) -> bool:
    """Whether this filesystem finds a folder under another case (macOS, Windows)."""
    return (folder.parent / folder.name.swapcase()).is_dir()


@pytest.mark.parametrize("lens", _PROJECTED)
@pytest.mark.parametrize("code", ["  NO-SUCH-PROJECT ", "alpha", " alpha "])
def test_a_code_in_another_case_is_the_projects_or_none(
        client: TestClient, data_root: Path, lens: str, code: str) -> None:
    """Trimmed, then looked up as the product looks a project up: where the
    filesystem folds case «alpha» is ALPHA and is stored as «ALPHA»; where
    it does not, it is no project (422). An unknown code is 422 everywhere."""
    r = client.post(_path(lens), json=_body(lens, project=code))
    if "alpha" in code and _folds_case(data_root / "projects" / "ALPHA"):
        assert r.status_code == 201 and r.json()["metadata"]["project"] == "ALPHA", f"{lens}: {r.text[:300]}"
    else:
        assert r.status_code == 422, f"{lens} {code!r}: {r.status_code} {r.text[:300]}"


def test_a_padded_project_listed_under_its_code(client: TestClient) -> None:
    r = client.post("/api/decisions", json=_body("decision", project=" ALPHA "))
    assert r.status_code == 201
    listed = client.get("/api/decisions", params={"project": "ALPHA"}).json()["decisions"]
    assert r.json()["metadata"]["id"] in [d["id"] for d in listed]


@pytest.mark.parametrize("code", [" alpha", "alpha ", " alpha "])
def test_architecture_form_with_a_padded_project_is_the_same_form(arch: TestClient, code: str) -> None:
    first = arch.post("/api/architecture", json=_form(project=code))
    assert first.status_code == 201, first.text
    rows = arch.get("/api/architecture", params={"project": "alpha"}).json()["architecture"]
    assert {r["project"] for r in rows} == {"alpha"} and len(rows) == 2
    again = arch.post("/api/architecture", json=_form())
    assert again.status_code == 200 and again.json()["existing"] is True, again.text
    assert again.json()["check_id"] == first.json()["check_id"]


def test_architecture_form_naming_no_project_after_trimming_is_422(arch: TestClient) -> None:
    assert arch.post("/api/architecture", json=_form(project=" no-such ")).status_code == 422


def test_architecture_form_in_another_case_is_the_projects_or_none(arch: TestClient, tmp_path: Path) -> None:
    r = arch.post("/api/architecture", json=_form(project="ALPHA"))
    if _folds_case(tmp_path / "data" / "projects" / "alpha"):
        assert r.status_code == 201, r.text
        rows = arch.get("/api/architecture", params={"project": "alpha"}).json()["architecture"]
        assert {row["project"] for row in rows} == {"alpha"}
    else:
        assert r.status_code == 422, r.text


def test_a_prompt_runs_text_is_the_named_exception(client: TestClient, data_root: Path) -> None:
    """A prompt's rating keeps no md_ref; its text is not compared
    (entitylib.TEXT_NOT_COMPARED): a same-id repost with other text is a
    repeat, and the stored text stays the first one."""
    assert TEXT_NOT_COMPARED == frozenset({"prompt_run"})
    body = {"prompt_id": "pm_1", "session_id": "s-1", "turn": "3", "note": "Rated",
            "l2": "What it says.", "created_date": "2608-10", "created_time": "09:00"}
    first = client.post("/api/prompt-runs", json=body)
    assert first.status_code == 201
    eid = first.json()["metadata"]["id"]
    docs = sorted((data_root / ENTITIES["prompt_run"].detail_dir).glob(f"*{eid}*.md"))
    assert len(docs) == 1
    before = docs[0].read_text(encoding="utf-8")
    for same in ({**body, "l2": "Other words."}, {**body, "created_time": "09:01", "l2": "Other words."}):
        again = client.post("/api/prompt-runs", json=same)
        assert again.status_code == 200 and again.json()["existing"] is True, again.text
    assert sorted((data_root / ENTITIES["prompt_run"].detail_dir).glob(f"*{eid}*.md")) == docs
    assert docs[0].read_text(encoding="utf-8") == before and "What it says." in before


# ---------------------------------------------------------------------------
# Round 4 (the final contract): a project, when sent, is a JSON string that
# names a project after trimming; anything else is 422 with nothing written
# ---------------------------------------------------------------------------

_NOT_A_CODE = {
    "int": 123, "true": True, "false": False, "float": 1.5, "null": None,
    "list": ["ALPHA"], "dict": {"code": "ALPHA"},
    "empty": "", "spaces": "   ", "tab": "\t",
}


@pytest.fixture(scope="module")
def malformed_project_world(tmp_path_factory):
    """One operator client for the cases required to leave every lens alone."""
    root = tmp_path_factory.mktemp("malformed-project")
    for project in ("ALPHA", "BETA", "123"):
        (root / "projects" / project).mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SP_EXAMPLES", "0")
        with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
            yield client, root


@pytest.mark.parametrize("lens", _PROJECTED)
@pytest.mark.parametrize("kind", sorted(_NOT_A_CODE))
def test_a_project_that_is_not_a_code_is_422_and_nothing_written(
        malformed_project_world, lens: str, kind: str) -> None:
    client, data_root = malformed_project_world
    # Even 123, a number spelling a real folder, is no project code.
    before = read_rows(data_root / ENTITIES[lens].csv)
    r = client.post(_path(lens), json=_body(lens, project=_NOT_A_CODE[kind]))
    assert r.status_code == 422, f"{lens} {kind}: {r.status_code} {r.text[:300]}"
    assert "project" in _detail(r)
    assert read_rows(data_root / ENTITIES[lens].csv) == before, f"{lens} {kind}: a row was written"


@pytest.mark.parametrize("lens", _PROJECTED)
def test_a_create_without_a_project_is_as_before(client: TestClient, lens: str) -> None:
    body = _body(lens)
    body.pop("project")
    r = client.post(_path(lens), json=body)
    assert r.status_code == 201, f"{lens}: {r.status_code} {r.text[:300]}"


@pytest.mark.parametrize("kind", sorted(_NOT_A_CODE) + ["missing"])
def test_architecture_form_project_that_is_not_a_code_is_422(arch: TestClient, kind: str) -> None:
    """The form always needs its project; a value that is no code is 422."""
    body = _form()
    if kind == "missing":
        body.pop("project")
    else:
        body["project"] = _NOT_A_CODE[kind]
    r = arch.post("/api/architecture", json=body)
    assert r.status_code == 422, f"{kind}: {r.status_code} {r.text}"
    assert arch.get("/api/architecture").json()["architecture"] == []


@pytest.mark.parametrize(("kind", "reason"), [
    ("missing", "architecture form needs `project`"),
    ("null", "project must be a text code"),
    ("empty", "project is empty: name a project, or leave project out"),
    ("spaces", "project is empty: name a project, or leave project out"),
    ("tab", "project is empty: name a project, or leave project out"),
])
def test_architecture_form_names_why_its_project_is_refused(arch: TestClient, kind: str, reason: str) -> None:
    body = _form()
    if kind == "missing":
        body.pop("project")
    else:
        body["project"] = _NOT_A_CODE[kind]
    r = arch.post("/api/architecture", json=body)
    assert r.status_code == 422 and _detail(r) == reason, f"{kind}: {r.status_code} {r.text}"


# ---------------------------------------------------------------------------
# A code is a folder's exact name, on a filesystem that folds case too
# (macOS and Windows found «alpha» in ALPHA's folder and stored «alpha»)
# ---------------------------------------------------------------------------


@pytest.fixture()
def folded_case(monkeypatch):
    """Path.is_dir and Path.exists as on a case-insensitive filesystem."""
    real_is_dir, real_exists = Path.is_dir, Path.exists

    def folded(real):
        def check(self, *a, **kw):
            if real(self, *a, **kw):
                return True
            parent = self.parent
            if real_is_dir(parent):
                for child in parent.iterdir():
                    if child.name.casefold() == self.name.casefold():
                        return real(child, *a, **kw)
            return False
        return check

    monkeypatch.setattr(Path, "is_dir", folded(real_is_dir))
    monkeypatch.setattr(Path, "exists", folded(real_exists))


def test_a_case_folding_filesystem_stores_the_folders_own_code(
        client: TestClient, data_root: Path, folded_case) -> None:
    from backend.entitylib import project_canonical
    store = client.app.state.store
    assert (data_root / "projects" / "alpha").is_dir()       # the filesystem folds case …
    assert project_canonical(store, "alpha") == "ALPHA"       # … the code stored is the folder's
    assert project_canonical(store, "ALPHA") == "ALPHA" and project_canonical(store, "nope") is None
    r = client.post("/api/decisions", json=_body("decision", project="alpha"))
    assert r.status_code == 201, r.text
    assert r.json()["metadata"]["project"] == "ALPHA"


@pytest.mark.parametrize("lens", _PROJECTED)
def test_every_lens_stores_the_folders_code_on_a_folding_filesystem(
        client: TestClient, data_root: Path, lens: str, folded_case) -> None:
    r = client.post(_path(lens), json=_body(lens, project=" alpha "))
    assert r.status_code == 201, f"{lens}: {r.status_code} {r.text[:300]}"
    eid = r.json()["metadata"]["id"]
    rows = read_rows(data_root / ENTITIES[lens].csv)
    assert [row["project"] for row in rows if row.get("id") == eid] == ["ALPHA"], lens
    # The same entry sent with the canonical code is the same entry: one id.
    again = client.post(_path(lens), json=_body(lens))
    assert again.status_code == 200 and again.json()["metadata"]["id"] == eid, f"{lens}: {again.text[:300]}"


def test_architecture_form_stores_the_folders_code_on_a_folding_filesystem(arch: TestClient, folded_case) -> None:
    r = arch.post("/api/architecture", json=_form(project="ALPHA"))
    assert r.status_code == 201, r.text
    rows = arch.get("/api/architecture", params={"project": "alpha"}).json()["architecture"]
    assert {row["project"] for row in rows} == {"alpha"}
