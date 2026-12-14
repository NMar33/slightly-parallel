"""A backup taken while agents write, restored on a clean install.

A real server on a copy of the demo data; tasks are written through the API
and chat messages through the capture hook, from several threads, while
two backups run. The second backup is restored into an empty data folder.
A ledger kept outside the server says what to find there: every task and
message acknowledged before that backup started. The restored folder must
read without a damaged file, and take a new write.

A task write does not wait out a backup: the server answers 503 with
Retry-After and the writer sends the same request again under the same
request_id (the task contract, note nt_34ba2cd5). However many times a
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
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import free_port
from fastapi.testclient import TestClient

from backend import backup
from backend.server import FIXTURES, create_app

HOOK = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "claude-code-capture.py"
BACKEND = Path(__file__).resolve().parents[1]
SESSION = "10ad0000-0000-4000-8000-00000000b4c0"


class Server:
    def __init__(self, root: Path, tmp: Path) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = {**os.environ, "SP_DATA_ROOT": str(root), "SP_PORT": str(self.port), "SP_SANDBOX": "1",
               "SP_EXAMPLES": "0", "SP_LOG_DIR": str(tmp / "logs"), "SP_BACKUP_ROOT": str(tmp / "backups")}
        with open(tmp / "server.log", "w", encoding="utf-8") as log:
            self.proc = subprocess.Popen([sys.executable, "-m", "backend.server"], cwd=BACKEND, env=env,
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
    # The only refusal a writer retried after is the one the contract names.
    assert all("backup or restore is in progress" in text for text in refused), refused[:3]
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


@pytest.mark.parametrize("route", sorted(_UNNAMED_ROUTES))
def test_a_task_write_refused_during_a_backup_wrote_nothing_and_sent_again_writes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    from backend import taskreview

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

        def a_backup() -> None:
            with backup.BUSY:
                held.set()
                release.wait(30)

        holder = threading.Thread(target=a_backup)
        holder.start()
        try:
            assert held.wait(10)
            before = _folder_bytes(root)
            refused = c.post(path, json=body)
            after = _folder_bytes(root)
            # The refusal the page repeats after: 503, the wait named, the server's sentence.
            assert refused.status_code == 503, refused.text
            assert refused.headers.get("Retry-After") == "2"
            assert "backup or restore is in progress" in refused.json()["detail"]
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
