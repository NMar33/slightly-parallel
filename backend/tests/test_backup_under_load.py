"""A backup taken while agents write, restored on a clean install.

A real server on a copy of the demo data; tasks are written through the API
and chat messages through the capture hook, from several threads, while
two backups run. The second backup is restored into an empty data folder.
A ledger kept outside the server says what to find there: every task and
message acknowledged before that backup started. The restored folder must
read without a damaged file, and take a new write.

A task write does not wait out a backup: the server answers 503 with
Retry-After and the writer sends the same request again under the same
request_id (the task contract). However many times a
request was sent, it makes one task.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import free_port
from fastapi.testclient import TestClient

from backend import backup
from backend.file_safety import acquire_flock
from backend.server import FIXTURES, create_app

HOOK = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "claude-code-capture.py"
BACKEND = Path(__file__).resolve().parents[1]
SESSION = "10ad0000-0000-4000-8000-00000000b4c0"


class Server:
    def __init__(self, root: Path, tmp: Path, argv: Sequence[str] = ("-m", "backend.server")) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = {**os.environ, "SP_DATA_ROOT": str(root), "SP_PORT": str(self.port), "SP_SANDBOX": "1",
               "SP_EXAMPLES": "0", "SP_LOG_DIR": str(tmp / "logs"), "SP_BACKUP_ROOT": str(tmp / "backups")}
        with open(tmp / "server.log", "w", encoding="utf-8") as log:
            self.proc = subprocess.Popen([sys.executable, *argv], cwd=BACKEND, env=env,
                                         stdout=log, stderr=subprocess.STDOUT)
        for _ in range(240):
            if self.proc.poll() is not None:
                raise RuntimeError("the server exited: " + (tmp / "server.log").read_text(encoding="utf-8")[-800:])
            try:
                req = urllib.request.Request(self.url + "/api/health", headers={"Sec-Fetch-Site": "same-origin"})
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.cookie = (r.headers.get("Set-Cookie") or "").split(";", 1)[0]
                return
            except OSError:
                time.sleep(0.5)
        self.stop()
        raise RuntimeError("the server did not answer")

    def post(self, path: str, body: dict, timeout: float = 120) -> dict:
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Cookie": self.cookie})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def write(self, path: str, body: dict, refused: list[str], *, tries: int = 600) -> dict:
        """One write as a client of the contract sends it: the same body again after each 503 that names a retry.

        ``refused`` collects the body of each such answer. Any other refusal is raised with its body.
        """
        for _ in range(tries):
            try:
                return self.post(path, body, 30)
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")
                if exc.code != 503 or not exc.headers.get("Retry-After"):
                    raise OSError(f"HTTP {exc.code}: {text[:300]}") from exc
                refused.append(text)
                # The server names seconds for a person's client; the test only yields the processor.
                time.sleep(0.05)
        raise OSError(f"still 503 after {tries} tries: {refused[-1][:300]}")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def _hook(root: Path, folder: Path, payload: dict) -> bool:
    proc = subprocess.run([sys.executable, str(HOOK), "--project", "alpha-labs", "--data-root", str(root)],
                          input=json.dumps({"session_id": SESSION, "cwd": str(folder), **payload}),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    return proc.returncode == 0


@pytest.mark.skipif(not hasattr(__import__("tarfile"), "data_filter"), reason="restore needs tarfile's data filter")
def test_a_backup_taken_while_agents_write_restores_everything_acknowledged_before_it(tmp_path: Path) -> None:
    root = tmp_path / "data"
    shutil.copytree(FIXTURES, root)
    folder = tmp_path / "work"
    folder.mkdir()
    server = Server(root, tmp_path)
    acked: list[tuple[float, str, str]] = []          # (when acknowledged, kind, what)
    made_tasks: list[tuple[dict, str]] = []           # (the request as sent, the id the server answered)
    refused: list[str] = []                           # bodies of the 503 answers a writer retried after
    stop = threading.Event()
    failures: list[str] = []

    def tasks(lane: int) -> None:
        n = 0
        while not stop.is_set():
            title = f"load {lane}-{n}"
            body = {"project": "alpha-labs", "title": title, "status": "todo", "actor": "operator",
                    "request_id": f"backup-load-{lane}-{n}"}
            try:
                answer = server.write("/api/tasks", body, refused)
                acked.append((time.time(), "task", title))
                made_tasks.append((body, answer["metadata"]["id"]))
            except OSError as exc:
                failures.append(f"{title}: {exc}")
            n += 1

    def messages() -> None:
        n = 0
        while not stop.is_set():
            text = f"load message {n}"
            if _hook(root, folder, {"hook_event_name": "UserPromptSubmit", "prompt": text}) and \
                    _hook(root, folder, {"hook_event_name": "Stop", "last_assistant_message": f"answer {n}"}):
                acked.append((time.time(), "message", text))
            n += 1

    writers = [threading.Thread(target=tasks, args=(i,)) for i in range(2)] + [threading.Thread(target=messages)]
    try:
        for w in writers:
            w.start()
        time.sleep(2)
        server.post("/api/backup/run", {"label": "under load, first"})
        time.sleep(1)
        started = time.time()
        made = server.post("/api/backup/run", {"label": "under load, second"})
        time.sleep(1)
        stop.set()
        for w in writers:
            w.join(60)
        # The same request sent once more is the task it already made, not a second one.
        again = [(task_id, server.write("/api/tasks", body, refused)) for body, task_id in made_tasks[-6:]]
    finally:
        stop.set()
        for w in writers:
            w.join(60)
        server.stop()
    assert not failures, failures[:3]
    # The only refusals a writer retried after are the two the contract names.
    assert all("backup or restore is in progress" in text or "Another task write is still running" in text
               for text in refused), refused[:3]
    assert again and all(answer["metadata"]["id"] == task_id and answer.get("existing") for task_id, answer in again), again[:2]
    with open(root / "tasks.csv", encoding="utf-8", newline="") as fh:
        written = [r.get("title") for r in csv.DictReader(fh) if str(r.get("title") or "").startswith("load ")]
    assert len(written) == len(set(written)) == len(made_tasks), \
        f"{len(written)} rows for {len(made_tasks)} acknowledged requests ({len(refused)} retried after 503)"
    name = made["archive"]["name"] if "archive" in made else made["name"]
    before = [a for a in acked if a[0] < started]
    assert sum(1 for a in before if a[1] == "task") >= 5 and any(a[1] == "message" for a in before), \
        f"too little written before the backup: {len(before)}"

    clean = tmp_path / "restored"
    clean.mkdir()
    backup.restore(tmp_path / "backups", name, clean)

    with open(clean / "tasks.csv", encoding="utf-8", newline="") as fh:
        restored = [r.get("title") for r in csv.DictReader(fh)]
    titles = set(restored)
    assert len(restored) == len(titles), "a task is in the backup twice"
    lost = [w for t, k, w in before if k == "task" and w not in titles]
    assert not lost, f"{len(lost)} acknowledged tasks are not in the backup: {lost[:5]}"
    chat = next((clean / "projects" / "alpha-labs" / "chats").glob(f"cc-{SESSION[:8]}*/chat.md"))
    text = chat.read_text(encoding="utf-8")
    gone = [w for t, k, w in before if k == "message" and w not in text]
    assert not gone, f"{len(gone)} acknowledged messages are not in the backup: {gone[:5]}"

    # The restored folder reads whole and takes a new write.
    with TestClient(create_app(data_root=clean, watch=False, run_monitor=False, autoinstall_skills=False),
                    base_url="http://127.0.0.1:8123") as c:
        doctor = c.get("/api/doctor").json()
        errors = [i for i in doctor.get("issues", []) if i.get("severity") == "error"]
        assert not errors, errors[:3]
        c.get("/api/health", headers={"Sec-Fetch-Site": "same-origin"})     # the page's cookie, kept by the client
        r = c.post("/api/tasks", json={"project": "alpha-labs", "title": "after the restore", "status": "todo", "actor": "operator"})
        assert r.status_code in (200, 201), r.text


# ---------------------------------------------------------------------------
# «Busy, retry» wrote nothing: the routes the page sends again without a request_id
# ---------------------------------------------------------------------------
#
# The page repeats a task write that was refused because a backup holds task
# writes (frontend/src/lib/getJson.ts, BUSY_UNNAMED). That is safe only for a
# route whose refusal leaves the data folder as it was, byte for byte. Each
# route named there is proved here; a route that fails this is taken off
# that list, not excused.

def _folder_bytes(root: Path) -> dict[str, bytes]:
    """Every file of the data folder, by path. Lock files hold no data (backups leave them out too)."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock")}


def _rows(root: Path, name: str) -> list[dict[str, str]]:
    path = root / name
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _events(root: Path, task: str, field: str) -> list[dict[str, str]]:
    return [e for e in _rows(root, "task_events.csv") if e.get("task_id") == task and e.get("field") == field]


def _task_row(root: Path, task: str) -> dict[str, str]:
    return next(r for r in _rows(root, "tasks.csv") if r.get("id") == task)


# name → (the path and body for a task id, what «written once» looks like afterwards)
_UNNAMED_ROUTES: dict[str, tuple[Any, Any]] = {
    "create": (lambda t: ("/api/tasks", {"project": "alpha", "title": "made while busy", "status": "todo", "actor": "operator",
                                         "created_date": "2612-14", "created_time": "10:00"}),
               lambda root, t: sum(1 for r in _rows(root, "tasks.csv") if r.get("title") == "made while busy") == 1),
    "update a field": (lambda t: (f"/api/tasks/{t}/update", {"status": "doing", "actor": "operator"}),
                       lambda root, t: _task_row(root, t)["status"] == "doing" and len(_events(root, t, "status")) == 1),
    "update the text": (lambda t: (f"/api/tasks/{t}/update", {"description": "said once", "actor": "operator"}),
                        lambda root, t: len(_events(root, t, "description")) == 1),
    "turn": (lambda t: (f"/api/tasks/{t}/turn", {"text": "the next round", "actor": "operator"}),
             lambda root, t: len(_events(root, t, "turn")) == 1),
    "archive": (lambda t: (f"/api/tasks/{t}/archive", {"actor": "operator"}),
                lambda root, t: bool(_task_row(root, t)["archived_at"]) and len(_events(root, t, "archived")) == 1),
    "easy": (lambda t: (f"/api/tasks/{t}/easy", {"marked": True, "actor": "operator"}),
             lambda root, t: bool(_task_row(root, t)["easy_at"])),
    "move to a project": (lambda t: (f"/api/tasks/{t}/move", {"to": "beta", "actor": "operator"}),
                          lambda root, t: _task_row(root, t)["project"] == "beta" and len(_events(root, t, "project")) == 1),
    "delete": (lambda t: (f"/api/tasks/{t}/delete", {"actor": "operator"}),
               lambda root, t: all(r.get("id") != t for r in _rows(root, "tasks.csv"))),
}


def _short_task_lock_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait for the task lock, 5 s on a real server, is over at once here."""
    from functools import partial

    from backend import taskreview

    monkeypatch.setattr(taskreview, "acquire_flock", partial(taskreview.acquire_flock, timeout_s=0.05))


@pytest.mark.parametrize("busy", ["backup", "task write"])
@pytest.mark.parametrize("route", sorted(_UNNAMED_ROUTES))
def test_a_task_write_refused_while_the_server_is_busy_wrote_nothing_and_sent_again_writes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, busy: str,
) -> None:
    from backend import taskreview

    _short_task_lock_wait(monkeypatch)

    root = tmp_path / "data"
    for code in ("alpha", "beta"):
        (root / "projects" / code).mkdir(parents=True)
    monkeypatch.setattr(taskreview, "TASK_BACKUP_BUSY_TIMEOUT_S", 0.05)
    request, written_once = _UNNAMED_ROUTES[route]
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False, autoinstall_skills=False),
                    base_url="http://127.0.0.1:8123") as c:
        c.get("/api/health", headers={"Sec-Fetch-Site": "same-origin"})
        made = c.post("/api/tasks", json={"project": "alpha", "title": "the task", "status": "todo", "actor": "operator",
                                           "description": "its text", "created_date": "2612-14", "created_time": "09:00"})
        assert made.status_code == 201, made.text
        task = made.json()["metadata"]["id"]
        path, body = request(task)

        held, release = threading.Event(), threading.Event()

        def a_holder() -> None:
            with backup.BUSY if busy == "backup" else acquire_flock(root / taskreview.TASK_DOMAIN_LOCK_NAME):
                held.set()
                release.wait(30)

        holder = threading.Thread(target=a_holder)
        holder.start()
        try:
            assert held.wait(10)
            before = _folder_bytes(root)
            refused = c.post(path, json=body)
            after = _folder_bytes(root)
            # The refusal the page repeats after: 503, the wait named, the server's sentence.
            assert refused.status_code == 503, refused.text
            assert refused.headers.get("Retry-After") == "2"
            said = "A backup or restore is in progress" if busy == "backup" else "Another task write is still running"
            assert refused.json()["detail"].startswith(said)
            assert refused.json()["detail"].endswith("; retry shortly."), "no ID is named: this route may take none"
            assert holder.is_alive() and not release.is_set()
        finally:
            release.set()
            holder.join(30)
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        assert changed == [], f"the refused write changed {changed}"

        # The same request once the backup is over, as the page sends it again: one write.
        again = c.post(path, json=body)
        assert again.status_code in (200, 201), again.text
        assert written_once(root, task)


def _old_task(c: TestClient, title: str = "an old task") -> str:
    """A task from before every task had a document: its first round makes one."""
    from backend.csvio import rewrite_rows
    from backend.entities import ENTITIES

    task = c.post("/api/tasks", json={"project": "alpha", "title": title, "status": "todo", "actor": "operator"})
    task_id = task.json()["metadata"]["id"]

    def without_document(rows: list[dict[str, str]]) -> bool:
        next(r for r in rows if r["id"] == task_id)["md_ref"] = ""
        return True

    store = c.app.state.store
    rewrite_rows(store.data_root / "tasks.csv", ENTITIES["task"].columns, without_document)
    store.rebuild()
    return task_id


@pytest.fixture()
def alpha(tmp_path: Path) -> Iterator[tuple[TestClient, Path]]:
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False, autoinstall_skills=False),
                    base_url="http://127.0.0.1:8123", raise_server_exceptions=False) as c:
        c.get("/api/health", headers={"Sec-Fetch-Site": "same-origin"})
        yield c, root


def test_the_first_round_of_a_task_without_a_document_is_written_under_one_hold(alpha, monkeypatch) -> None:
    """Its document and its round were two locked writes: a backup between them refused a half-done request."""
    from backend import taskreview

    c, root = alpha
    task = _old_task(c)
    held, real = [], taskreview.acquire_task_domain_lock

    @contextmanager
    def counted(data_root):
        if taskreview.task_domain_depth(data_root) == 0:
            held.append(1)
        with real(data_root):
            yield

    monkeypatch.setattr(taskreview, "acquire_task_domain_lock", counted)
    made = c.post(f"/api/tasks/{task}/turn", json={"text": "the first words", "actor": "operator"})
    assert made.status_code == 201 and made.json()["existing"] is False, made.text
    assert len(held) == 1 and _task_row(root, task)["md_ref"]
    assert made.json()["description"] == "the first words" and len(_events(root, task, "turn")) == 1


def _round(c: TestClient, task: str, text: str, request_id: str = "") -> Any:
    return c.post(f"/api/tasks/{task}/turn", json={"text": text, "actor": "operator",
                                                   **({"request_id": request_id} if request_id else {})})


@pytest.mark.parametrize("stopped", ["", "append_history", "rebuild"], ids=["answer lost", "before the event", "before the views"])
def test_a_named_round_sent_again_is_the_round_it_made(alpha, monkeypatch, stopped: str) -> None:
    from backend.db import ViewStore
    from backend.routers import tasks_extra

    c, root = alpha
    task = _old_task(c)
    if stopped:
        def stops(*_a, **_k):
            raise RuntimeError("the server stopped here")

        # The document step of an old task goes through the update path: only the round itself is stopped.
        real = tasks_extra.write_task_doc

        def then_stops(*args, **kwargs):
            real(*args, **kwargs)
            if args[3]:
                patch.setattr(*((tasks_extra, stopped) if stopped == "append_history" else (ViewStore, stopped)), stops)

        with monkeypatch.context() as patch:
            patch.setattr(tasks_extra, "write_task_doc", then_stops)
            assert _round(c, task, "the next round", "one-round").status_code == 500
        assert len(_events(root, task, "turn")) == (0 if stopped == "append_history" else 1)
    else:
        assert _round(c, task, "the next round", "one-round").status_code == 201

    again = _round(c, task, "the next round", "one-round")
    assert (again.status_code, again.json()["existing"], again.json()["turn"]) == (200, True, 1), again.text
    assert [t["text"] for t in again.json()["turns"]] == ["the next round"]
    assert len(_events(root, task, "turn")) == 1, "the round has its one event, also after a stop"
    assert [e["field"] for e in c.get(f"/api/tasks/{task}/events").json()["events"]].count("turn") == 1
    assert _round(c, task, "other words", "one-round").status_code == 409


def test_a_named_round_is_found_by_its_id_and_never_by_its_words(alpha, monkeypatch) -> None:
    from backend.routers import tasks_extra

    c, root = alpha
    task = _old_task(c)
    assert _round(c, task, "first").json()["turn"] == 1

    # Refused before anything was written; another round with the same words comes between.
    def stops(*_a, **_k):
        raise RuntimeError("the server stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(tasks_extra, "write_task_doc", stops)
        assert _round(c, task, "again", "mine").status_code == 500
    assert _round(c, task, "again").json()["turn"] == 2
    mine = _round(c, task, "again", "mine")
    assert (mine.status_code, mine.json()["turn"], mine.json()["ref"]) == (201, 3, f"{task}.3")

    # The operator rewords it, and more rounds follow: the ID still names round 3.
    assert c.post(f"/api/tasks/{task}/update", json={"actor": "operator", "turn": {"n": 3, "text": "reworded"}}).status_code == 200
    assert _round(c, task, "again", "another").json()["turn"] == 4
    replay = _round(c, task, "again", "mine")
    assert (replay.status_code, replay.json()["turn"], replay.json()["ref"]) == (200, 3, f"{task}.3")
    assert [t["text"] for t in replay.json()["turns"]] == ["first", "again", "reworded", "again"]
    assert [e["new_value"] for e in _events(root, task, "turn") if e["new_value"] != "(edited)"] == ["1", "2", "3", "4"]


def test_a_refused_round_does_not_use_up_its_id(alpha, monkeypatch) -> None:
    from backend import turns

    c, _root = alpha
    task = _old_task(c)
    _round(c, task, "first")
    with monkeypatch.context() as patch:
        patch.setattr(turns, "MAX_TURNS", 1)
        assert _round(c, task, "one too many", "mine").status_code == 422
    assert _round(c, task, "shorter", "mine").status_code == 201


def test_a_comment_and_a_round_under_one_id_are_two_writes(alpha) -> None:
    c, root = alpha
    task = _old_task(c)
    _round(c, task, "first")
    said = c.post(f"/api/tasks/{task}/update", json={"actor": "operator", "comment": "a note", "request_id": "same"})
    assert said.status_code == 200, said.text
    assert _round(c, task, "second", "same").status_code == 201
    again = c.post(f"/api/tasks/{task}/update", json={"actor": "operator", "comment": "a note", "request_id": "same"})
    assert again.json().get("existing") is True and _round(c, task, "second", "same").json()["existing"] is True
    assert len(_events(root, task, "comment")) == 1 and len(_events(root, task, "turn")) == 2


def test_a_round_after_a_stopped_write_keeps_the_text_and_the_comment(alpha, monkeypatch) -> None:
    """The view still says the task has no document; the files say it has a text."""
    c, root = alpha
    store = c.app.state.store
    task = _old_task(c)

    def stops(*_a, **_k):
        raise OSError("the server stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(store, "rebuild_tasks", stops)
        r = c.post(f"/api/tasks/{task}/update", json={"actor": "operator", "description": "initial spec",
                                                      "comment": "my note", "request_id": "c1"})
        assert r.status_code == 500
    assert not store.query_one("SELECT md_ref FROM tasks_mutual WHERE id = ?", (task,))["md_ref"], "the view is behind"

    made = _round(c, task, "round 2", "r1")
    assert (made.status_code, made.json()["turn"]) == (201, 2), made.text
    first, second = made.json()["turns"]
    assert first["text"].startswith("initial spec") and "my note" in first["text"] and second["text"] == "round 2"
    assert all(e["new_value"] != "(updated)" for e in _events(root, task, "description")[1:])


def test_a_round_for_a_task_the_view_does_not_know_yet(alpha, monkeypatch) -> None:
    """A create that stopped after its row: the task is in the files, so it is found. (Its text is written later in
    a create, and comes when the create is sent again; here there is none to keep.)"""
    from backend.db import ViewStore

    c, root = alpha

    def stops(*_a, **_k):
        raise OSError("the server stopped here")

    with monkeypatch.context() as patch:
        for name in ("rebuild", "rebuild_tasks"):
            patch.setattr(ViewStore, name, stops)
        c.post("/api/tasks", json={"project": "alpha", "title": "new", "status": "todo", "actor": "operator"})
    (row,) = _rows(root, "tasks.csv")
    assert c.app.state.store.query_one("SELECT id FROM tasks_mutual WHERE id = ?", (row["id"],)) is None
    made = _round(c, row["id"], "the first words")
    assert made.status_code == 201 and [t["text"] for t in made.json()["turns"]] == ["the first words"], made.text


@pytest.mark.parametrize("ref", ["", "../../x-turn.md"])
def test_a_row_that_lost_its_document_finds_it_again(alpha, ref) -> None:
    from backend.csvio import rewrite_rows
    from backend.entities import ENTITIES

    c, root = alpha
    task = _old_task(c)
    _round(c, task, "the first words")
    kept = _task_row(root, task)["md_ref"]

    def lost(rows: list[dict[str, str]]) -> bool:
        next(r for r in rows if r["id"] == task)["md_ref"] = ref
        return True

    rewrite_rows(root / "tasks.csv", ENTITIES["task"].columns, lost)
    c.app.state.store.rebuild()
    made = _round(c, task, "the next")
    assert [t["text"] for t in made.json()["turns"]] == ["the first words", "the next"], made.text
    assert _task_row(root, task)["md_ref"] == kept


@pytest.mark.parametrize("why", ["too many rounds", "the ID is taken"])
def test_a_refused_round_writes_nothing_also_without_a_document(alpha, monkeypatch, why) -> None:
    from backend import turns
    from backend.csvio import rewrite_rows
    from backend.entities import ENTITIES

    c, root = alpha
    task = _old_task(c)
    _round(c, task, "first", "mine")

    def lost(rows: list[dict[str, str]]) -> bool:
        next(r for r in rows if r["id"] == task)["md_ref"] = ""
        return True

    rewrite_rows(root / "tasks.csv", ENTITIES["task"].columns, lost)
    c.app.state.store.rebuild()
    if why == "too many rounds":
        monkeypatch.setattr(turns, "MAX_TURNS", 1)
    before = _folder_bytes(root)
    refused = _round(c, task, "other words", "mine" if why == "the ID is taken" else "")
    assert refused.status_code == (409 if why == "the ID is taken" else 422), refused.text
    after = _folder_bytes(root)
    assert [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)] == []


def test_a_round_with_other_line_ends_is_the_same_round(alpha) -> None:
    c, root = alpha
    task = _old_task(c)
    made = _round(c, task, "line 1\r\nline 2\rline 3", "mine")
    again = _round(c, task, "line 1\nline 2\nline 3", "mine")
    assert again.status_code == 200 and again.json()["existing"], again.text
    assert made.json()["turns"] == again.json()["turns"] and made.json()["description"] == "line 1\nline 2\nline 3"
    assert len(_events(root, task, "turn")) == 1


def test_the_page_knows_both_busy_sentences() -> None:
    """The page sends an unnamed write again only after these words (frontend/src/lib/getJson.ts)."""
    import re

    from backend import taskreview

    repo = Path(__file__).resolve().parents[2]
    said = re.findall(r'_busy\("([^"]+)"\)', Path(taskreview.__file__).read_text(encoding="utf-8"))
    listed = re.search(r"const BUSY_SENTENCES = \[(.+)\]", (repo / "frontend/src/lib/getJson.ts").read_text(encoding="utf-8"))
    assert listed is not None and len(set(said)) == 2, said
    known = re.findall(r"'([^']+)'", listed[1])
    assert all(any(words in sentence for words in known) for sentence in said), (said, known)


def test_a_long_wait_for_another_task_writer_is_not_called_a_backup(tmp_path: Path, monkeypatch) -> None:
    from fastapi import HTTPException

    from backend import taskreview

    monkeypatch.setattr(taskreview, "TASK_WRITER_LOCK_TIMEOUT_S", 0.2)
    held, release = threading.Event(), threading.Event()

    def a_writer() -> None:
        with taskreview.task_write_guard(tmp_path):
            held.set()
            release.wait(30)

    writer = threading.Thread(target=a_writer)
    writer.start()
    try:
        assert held.wait(10)
        with pytest.raises(HTTPException) as refused, taskreview.task_write_guard(tmp_path):
            pass
    finally:
        release.set()
        writer.join(30)
    assert refused.value.status_code == 503 and refused.value.detail.startswith("Another task write is still running")
    with taskreview.task_write_guard(tmp_path), taskreview.task_write_guard(tmp_path):
        pass                                    # both locks came back, and one thread may hold them twice


def test_task_writers_in_a_queue_never_see_a_backup(tmp_path: Path, monkeypatch) -> None:
    """No wait for a backup at all here: one glimpse of the lock taken without its owner would be a refusal."""
    from backend import taskreview

    monkeypatch.setattr(taskreview, "TASK_BACKUP_BUSY_TIMEOUT_S", 0)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    done: list[int] = []

    def writes() -> None:
        for _ in range(200):
            with taskreview.acquire_backup_busy_for_task():
                done.append(1)

    try:
        with ThreadPoolExecutor(8) as pool:
            for job in [pool.submit(writes) for _ in range(8)]:
                job.result(60)
    finally:
        sys.setswitchinterval(interval)
    assert len(done) == 1600


def test_a_lock_error_inside_a_task_write_is_not_called_busy(alpha, monkeypatch) -> None:
    from backend import taskreview
    from backend.file_safety import FileSafetyError

    c, _root = alpha

    def fails(*_a, **_k):
        raise FileSafetyError("could not acquire flock on another file")

    monkeypatch.setattr(taskreview, "resume_task_ops", fails)
    r = c.post("/api/tasks", json={"project": "alpha", "title": "t", "status": "todo", "actor": "operator"})
    assert r.status_code == 500 and "Retry-After" not in r.headers
