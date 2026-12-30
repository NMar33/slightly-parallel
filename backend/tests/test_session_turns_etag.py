"""The history's turns answer 304 while the requested chats stay as they were."""

import json
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from backend import gitwork
from tests.conftest import make_chat
from tests.test_gitwork import _commit, _repo

ASKED, OTHER = "cc-0000aaaa", "cc-0000bbbb"
TURNS = [("2026-11-01T10:00:00", "first question", "first answer"),
         ("2026-11-01T14:00:00", "second question", "second answer")]


def _turns(client: TestClient, ids: str, tag: str = ""):
    return client.get(f"/api/sessions/turns?ids={ids}", headers={"If-None-Match": tag} if tag else {})


def test_a_write_elsewhere_keeps_the_tag_and_a_change_here_moves_it(client: TestClient, data_root: Path) -> None:
    store = client.app.state.store  # type: ignore[attr-defined]
    make_chat(data_root, "ALPHA", ASKED, TURNS)
    make_chat(data_root, "ALPHA", OTHER, TURNS)
    store.rebuild()
    ids = ",".join(r["id"] for r in store.query("SELECT id FROM sessions WHERE agent_id = ? ORDER BY id", (ASKED,)))
    assert len(ids.split(",")) == 2
    first = _turns(client, ids)
    assert first.status_code == 200
    tag = first.headers["ETag"]
    assert _turns(client, ids, tag).status_code == 304

    # Another chat gains a turn: the catalogue moved, these turns did not.
    make_chat(data_root, "ALPHA", OTHER, [*TURNS, ("2026-11-01T18:00:00", "third", "reply")])
    store.rebuild()
    assert _turns(client, ids, tag).status_code == 304

    # The requested chat's text changes inside a session: a new answer.
    make_chat(data_root, "ALPHA", ASKED, [TURNS[0], ("2026-11-01T14:00:00", "second question", "edited answer")])
    store.rebuild()
    again = _turns(client, ids, tag)
    assert again.status_code == 200 and again.headers["ETag"] != tag
    said = [t.get("agent") for ts in again.json()["turns"].values() for t in ts]
    assert "edited answer" in said
    assert _turns(client, ids, again.headers["ETag"]).status_code == 304


def test_the_turns_keep_the_sessions_table_order(client: TestClient, data_root: Path) -> None:
    store = client.app.state.store  # type: ignore[attr-defined]
    make_chat(data_root, "ALPHA", ASKED, TURNS)
    make_chat(data_root, "ALPHA", OTHER, TURNS)
    store.rebuild()
    in_table = [r["id"] for r in store.query("SELECT id FROM sessions")]
    asked = list(reversed(in_table))
    got = _turns(client, ",".join(asked + asked[:1] + [" ", "ses_missing"])).json()["turns"]
    assert list(got) == in_table


# From the critic (6 Dec): another chat's stamps change this chat's work.
STAMP_DAY = (datetime.now().date() - timedelta(days=10)).isoformat()
STAMP_TURNS = [(f"{STAMP_DAY}T10:00:00", "first question", "first answer"),
               (f"{STAMP_DAY}T10:10:00", "second question", "second answer")]


def test_a_new_stamp_of_the_asked_chat_moves_the_tag(client: TestClient, data_root: Path, tmp_path: Path) -> None:
    gitwork.forget()
    store = client.app.state.store  # type: ignore[attr-defined]
    repo = _repo(tmp_path)
    _commit(repo, f"{STAMP_DAY}T10:03:00", "one", {"a.py": "1\n"})
    make_chat(data_root, "ALPHA", ASKED, STAMP_TURNS)
    d = data_root / "projects" / "ALPHA" / "chats" / ASKED
    meta = json.loads((d / "meta.json").read_text())
    meta["cwd"] = str(repo)
    (d / "meta.json").write_text(json.dumps(meta))
    store.rebuild()
    ids = ",".join(r["id"] for r in store.query("SELECT id FROM sessions WHERE agent_id = ? ORDER BY id", (ASKED,)))
    first = None
    for _ in range(50):
        first = _turns(client, ids)
        if "ETag" in first.headers:
            break
        import time; time.sleep(0.2)
    tag = first.headers["ETag"]
    before = first.json()
    assert _turns(client, ids, tag).status_code == 304
    # The hook stamps turn 2 after the answer: an uncommitted edit.
    (d / "work.jsonl").write_text(json.dumps({
        "turn": 2, "at": f"{STAMP_DAY}T10:12:00", "head": "", "commits": [],
        "dirty": {"files": 1, "add": 4, "del": 1, "paths": [{"path": "c.py", "add": 4, "del": 1}]},
    }) + "\n", encoding="utf-8")
    store.rebuild()
    fresh = _turns(client, ids).json()
    again = _turns(client, ids, tag)
    assert fresh != before, "fixture: the stamp must change the body"
    assert again.status_code == 200, "stale 304: the body changed but the old tag still answers 304"


def test_another_chats_stamp_that_claims_the_commit_moves_the_tag(client: TestClient, data_root: Path, tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import time
    gitwork.forget()
    monkeypatch.setattr(gitwork, "OWNERS_RECHECK_S", 0.0)
    store = client.app.state.store  # type: ignore[attr-defined]
    repo = _repo(tmp_path)
    _commit(repo, f"{STAMP_DAY}T10:03:00", "one", {"a.py": "1\n"})
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    for agent in (ASKED, OTHER):
        make_chat(data_root, "ALPHA", agent, STAMP_TURNS)
        d = data_root / "projects" / "ALPHA" / "chats" / agent
        meta = json.loads((d / "meta.json").read_text())
        meta["cwd"] = str(repo)
        (d / "meta.json").write_text(json.dumps(meta))
    store.rebuild()
    ids = ",".join(r["id"] for r in store.query("SELECT id FROM sessions WHERE agent_id = ? ORDER BY id", (ASKED,)))
    for _ in range(50):
        first = _turns(client, ids)
        if "ETag" in first.headers:
            break
        time.sleep(0.2)
    tag = first.headers["ETag"]
    before = first.json()
    assert _turns(client, ids, tag).status_code == 304
    # The other chat's hook stamps its turn and lists the commit as its own.
    (data_root / "projects" / "ALPHA" / "chats" / OTHER / "work.jsonl").write_text(json.dumps({
        "turn": 1, "at": f"{STAMP_DAY}T10:05:00", "started": f"{STAMP_DAY}T10:00:00", "head": sha, "commits": [sha],
        "dirty": {"files": 0, "add": 0, "del": 0, "paths": []},
    }) + "\n", encoding="utf-8")
    store.rebuild()
    fresh = _turns(client, ids).json()
    again = _turns(client, ids, tag)
    assert fresh != before, "fixture: the other chat's stamp must change the body"
    assert again.status_code == 200, "stale 304"
