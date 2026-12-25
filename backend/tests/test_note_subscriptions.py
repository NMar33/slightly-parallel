"""Tests for note subscriptions and automatic summary delivery.

Covers every guarantee invariant on invented records:
- auto-subscription (author + task active chat) and explicit note_subscribe {id, off?};
- ten-second quiet window and seven-minute deadline, full-block context, rapid-edit dedup, and reply_to amendments;
- new note versions (notecarry carry-over never resent; item removed before quiet window not lost);
- real create_app restart between mark and dispatch -> sent exactly once (msgledger return_key);
- archived subscriber chat skipped without losing subscription, resumes on next act without backfill;
- honest delivery status from msgledger (never claims received when terminal landed_at is empty);
- zero ViewStore / disk-catalogue rebuilds when writing notes-delivery/dispatches.csv;
- traversers: backup/restore, project delete/restore, note archive, storage_sync;
- privacy: sp.log receives IDs only, never operator text; no historical spam on upgrade.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from backend import backup, chatstore, memberships, msgledger, notelib, notesubs, project_admin, storage_sync, watcher
from backend.db import ViewStore
from backend.server import create_app
from tests.conftest import closed_folder, needs_closed_folders


def _make_chat(root: Path, project: str, agent_id: str, *, archived: bool = False) -> Path:
    folder = root / chatstore.PROJECTS / project / chatstore.CHATS / agent_id
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, str | bool] = {
        "agent_id": agent_id,
        "project": project,
        "tool": "claude-code",
        "created_date": "2612-18",
        "last_active": "2026-12-18T10:00:00",
    }
    if archived:
        meta["archived"] = True
        meta["archived_at"] = "2612-18"
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return folder


def _setup_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    _make_chat(root, "alpha", "cc-11111111")
    _make_chat(root, "alpha", "cc-22222222")
    _make_chat(root, "alpha", "ag-33333333")
    return root


def _write_note(store: ViewStore, *, agent_id: str = "cc-11111111", task_id: str = "", text: str | None = None) -> dict:
    body = text or (
        "# Synthetic Design Note\n\n"
        "## Format\n\n"
        "```choice Pick export format\n"
        "1. CSV with headers\n"
        "2. JSON Lines\n"
        "```\n\n"
        "## Steps\n\n"
        "- [ ] Confirm synthetic migration\n"
    )
    return notelib.write(store, {
        "agent_id": agent_id,
        "project": "alpha",
        "kind": "actions",
        "text": body,
        **({"task_id": task_id} if task_id else {}),
    })


def _first_item(note_id: str, body: str, kind: str) -> str:
    parsed = notelib.parse(note_id, body)
    return next(it["id"] for it in parsed["items"] if it["type"] == kind)


def _future_epoch(seconds: float = 120.0) -> float:
    return (datetime.now() + timedelta(seconds=seconds)).timestamp()


def test_auto_subscribe_manual_subscribe_quiet_window_full_context_and_amendment(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    # Create an open task owned by cc-22222222 so both author (cc-11111111) and task chat auto-subscribe.
    (root / "tasks.csv").write_text(
        "id,title,status,project,agent_id,archived_at\n"
        "tk_aaaa1111,Synthetic Task,doing,alpha,cc-22222222,\n",
        encoding="utf-8",
    )
    store = ViewStore(root)
    store.rebuild()
    made = _write_note(store, agent_id="cc-11111111", task_id="tk_aaaa1111")
    nid = made["id"]
    full = notelib.one(store, nid)
    q_id = _first_item(nid, full["body"], "choice")
    c_id = _first_item(nid, full["body"], "check")

    # Author + task active chat auto-subscribed; third chat subscribes manually.
    sub_res = notesubs.subscribe(store, nid, "ag-33333333")
    assert sub_res["subscribed"] is True
    assert set(sub_res["subscribers"]) == {"cc-11111111", "cc-22222222", "ag-33333333"}

    # Task chat unsubscribes -> must not receive the summary.
    off_res = notesubs.subscribe(store, nid, "cc-22222222", off=True)
    assert off_res["subscribed"] is False
    assert set(off_res["subscribers"]) == {"cc-11111111", "ag-33333333"}

    # Operator answers choice (rapidly switching 0 -> 1), ticks check, and leaves a comment.
    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 1, "version": 1})
    notelib.mark(store, nid, {"item": c_id, "kind": "tick", "value": True, "version": 1})
    notelib.comment(store, nid, {"item": q_id, "text": "Use compact JSON Lines."})

    # Inside quiet window (t = now + 5s): nothing sent, status is pending.
    assert notesubs.flush_due(store, now=_future_epoch(5.0)) == []
    st_pending = notesubs.delivery_status(store, {nid})[nid]["items"][q_id]
    assert {e["chat"] for e in st_pending} == {"cc-11111111", "ag-33333333"}
    assert all(e["state"] == "pending" for e in st_pending)

    # After quiet window (t = now + 120s): sent once to each active subscriber from "notes".
    sent = notesubs.flush_due(store, now=_future_epoch(120.0))
    assert len(sent) == 2
    assert {r["chat"] for r in sent} == {"cc-11111111", "ag-33333333"}

    rows = msgledger.read_rows(root)
    assert len(rows) == 2
    by_to = {r["to_agent"]: r for r in rows}
    assert "cc-22222222" not in by_to
    first_msg = by_to["cc-11111111"]
    assert first_msg["from_agent"] == msgledger.NOTES_SENDER
    # Marker formats with Russian label and parses cleanly through MARKER_RE.
    mk = msgledger.marker(first_msg["from_agent"], first_msg["id"])
    assert "(заметки)" in mk
    m = msgledger.MARKER_RE.match(mk)
    assert m is not None and m.group(1) == msgledger.NOTES_SENDER and m.group(2) == first_msg["id"]

    # Full block context + latest choice (option 2, not superseded option 1) + check + comment.
    txt = first_msg["text"]
    assert nid in txt
    assert "Pick export format" in txt
    assert "1. CSV with headers" in txt
    assert "→ 2. JSON Lines" in txt
    assert "Confirm synthetic migration" in txt
    assert "Use compact JSON Lines." in txt

    # Amendment: operator changes answer to option 0 -> threaded onto first_msg via reply_to.
    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    sent2 = notesubs.flush_due(store, now=_future_epoch(240.0))
    assert len(sent2) == 2
    all_rows = msgledger.read_rows(root)
    amend = [r for r in all_rows if r["to_agent"] == "cc-11111111" and r["id"] != first_msg["id"]][0]
    assert amend["reply_to"] == first_msg["id"]
    assert "поправка" in amend["text"].lower()
    assert "→ 1. CSV with headers" in amend["text"]


def test_notecarry_across_versions_never_resends_and_deleted_item_still_sends(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    made = _write_note(store)
    nid = made["id"]
    v1_full = notelib.one(store, nid)
    q_id = _first_item(nid, v1_full["body"], "choice")

    # 1. Operator answers on v1 and summary is delivered.
    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    assert len(notesubs.flush_due(store, now=_future_epoch(120.0))) == 1
    assert len(msgledger.read_rows(root)) == 1

    # Author reads v1 acts and writes v2 keeping the same question (carried by notecarry) plus a new question.
    notelib.mark_read(store, nid, {"agent_id": "cc-11111111", "seen": list(notelib.acts_count(store, nid))})
    v2_body = (
        "# Synthetic Design Note\n\n"
        "## Format\n\n"
        "```choice Pick export format\n"
        "1. JSON Lines\n"
        "2. CSV with headers\n"
        "```\n\n"
        "## Temporary\n\n"
        "```choice Keep temporary block?\n"
        "1. Keep\n"
        "2. Drop\n"
        "```\n"
    )
    notelib.write(store, {"id": nid, "base": 1, "agent_id": "cc-11111111", "project": "alpha", "kind": "actions", "text": v2_body})
    # Carried answer on v2 must NOT trigger any resend.
    assert notesubs.flush_due(store, now=_future_epoch(240.0)) == []
    assert len(msgledger.read_rows(root)) == 1

    # 2. Operator answers the temporary question on v2, then author writes v3 REMOVING that question BEFORE quiet window ends.
    v2_full = notelib.one(store, nid)
    temp_q = [it["id"] for it in notelib.parse(nid, v2_full["body"])["items"] if it["type"] == "choice"][1]
    notelib.mark(store, nid, {"item": temp_q, "kind": "answer", "value": 1, "version": 2})
    notelib.mark_read(store, nid, {"agent_id": "cc-11111111", "seen": list(notelib.acts_count(store, nid))})
    v3_body = "# Synthetic Design Note\n\n## Format\n\nText only now.\n"
    notelib.write(store, {"id": nid, "base": 2, "agent_id": "cc-11111111", "project": "alpha", "kind": "actions", "text": v3_body})

    # Quiet window fires -> pending answer from v2 MUST NOT be lost and reads its full block from v002.md!
    sent = notesubs.flush_due(store, now=_future_epoch(360.0))
    assert len(sent) == 1
    latest = msgledger.read_rows(root)[-1]
    assert "Keep temporary block?" in latest["text"]
    assert "→ 2. Drop" in latest["text"]
    assert "(v2)" in latest["text"]


def test_real_create_app_restart_sends_exactly_once_and_honest_delivery_states(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)

    # Boot 1: create note and record operator answer through real HTTP API, then shut down before quiet window.
    app1 = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app1) as c1:
        made = _write_note(app1.state.store)
        nid = made["id"]
        q_id = _first_item(nid, notelib.one(app1.state.store, nid)["body"], "choice")
        r = c1.post(f"/api/notes/{nid}/marks", json={"item": q_id, "kind": "answer", "value": 0, "version": 1})
        assert r.status_code == 200, r.text
        # Feed reports honest pending status before restart.
        feed = c1.get("/api/notes/feed").json()
        assert feed["delivery"][nid]["items"][q_id][0]["state"] == "pending"

    # Boot 2 (fresh app instance after restart): quiet window elapses -> dispatched exactly once.
    app2 = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app2) as c2:
        sent = notesubs.flush_due(app2.state.store, now=_future_epoch(120.0))
        assert len(sent) == 1
        mid = sent[0]["msg_id"]
        # Second flush sends nothing.
        assert notesubs.flush_due(app2.state.store, now=_future_epoch(180.0)) == []
        assert len(msgledger.read_rows(root)) == 1

        # Honest status: terminal delivery with empty landed_at MUST still show "sent", NOT "received"!
        with msgledger.editing(root) as mrows:
            mrows[0]["delivered_via"] = "terminal"
            mrows[0]["delivered_at"] = "2026-12-18T10:02:00"
            mrows[0]["landed_at"] = ""
        feed_sent = c2.get("/api/notes/feed").json()
        assert feed_sent["delivery"][nid]["items"][q_id][0]["state"] == "sent"

        # Once landed_at is confirmed -> "received".
        with msgledger.editing(root) as mrows:
            mrows[0]["landed_at"] = "2026-12-18T10:02:03"
        feed_recv = c2.get("/api/notes/feed").json()
        assert feed_recv["delivery"][nid]["items"][q_id][0]["state"] == "received"

        # Once chat reads its inbox -> "read".
        inbox = c2.post("/api/messages/inbox", json={"agent_id": "cc-11111111"}).json()
        assert any(m["id"] == mid for m in inbox["unread"])
        feed_read = c2.get("/api/notes/feed").json()
        assert feed_read["delivery"][nid]["items"][q_id][0]["state"] == "read"


def test_archived_subscriber_skipped_without_deleting_sub_and_resumes_on_next_act_no_backfill(tmp_path: Path) -> None:
    """Archived subscriber is skipped without error,
    subscription stays intact, unarchiving does not backfill past acts, and the
    next act delivers normally."""
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    made = _write_note(store, text=(
        "# Archive Sub Test\n\n"
        "```choice First question\n1. A\n2. B\n```\n\n"
        "```choice Second question\n1. C\n2. D\n```\n"
    ))
    nid = made["id"]
    choices = [it["id"] for it in notelib.parse(nid, notelib.one(store, nid)["body"])["items"] if it["type"] == "choice"]

    # Archive cc-11111111's chat.
    _make_chat(root, "alpha", "cc-11111111", archived=True)
    notelib.mark(store, nid, {"item": choices[0], "kind": "answer", "value": 0, "version": 1})
    res1 = notesubs.flush_due(store, now=_future_epoch(120.0))
    assert res1 == [{"note_id": nid, "chat": "cc-11111111", "status": "skipped_archived"}]
    assert msgledger.read_rows(root) == []
    # Subscription itself was NOT removed.
    assert "cc-11111111" in notesubs.subscribers(store, {"id": nid, "agent_id": "cc-11111111"})

    # Unarchive chat: flushing again MUST NOT backfill First question!
    _make_chat(root, "alpha", "cc-11111111", archived=False)
    assert notesubs.flush_due(store, now=_future_epoch(240.0)) == []
    assert msgledger.read_rows(root) == []

    # Next operator act (Second question) delivers normally, without First question.
    notelib.mark(store, nid, {"item": choices[1], "kind": "answer", "value": 1, "version": 1})
    res2 = notesubs.flush_due(store, now=_future_epoch(360.0))
    assert len(res2) == 1 and res2[0]["status"] == "sent"
    rows = msgledger.read_rows(root)
    assert len(rows) == 1
    assert "Second question" in rows[0]["text"]
    assert "First question" not in rows[0]["text"]


def test_writing_dispatches_triggers_zero_catalogue_rebuilds(tmp_path: Path) -> None:
    """Product-path counter test: writing notes-delivery/dispatches.csv & subscriptions.csv
    is ignored by watcher.DebouncedHandler and triggers 0 ViewStore / disk_catalogue wakes."""
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()

    class _CounterCatalogue:
        def __init__(self) -> None:
            self.wakes = 0

        def wake(self) -> None:
            self.wakes += 1

    cat = _CounterCatalogue()
    store.disk_catalogue = cat
    rebuilds = [0]
    handler = watcher.DebouncedHandler(
        on_change=lambda: rebuilds.__setitem__(0, rebuilds[0] + 1),
        delay_ms=10,
        root=root,
        on_event=store.note_watch_event,
    )
    try:
        assert not watcher.DebouncedHandler._relevant(str(root / notesubs.DISPATCHES_FILE), root)
        assert not watcher.DebouncedHandler._relevant(str(root / notesubs.SUBSCRIPTIONS_FILE), root)

        made = _write_note(store)
        nid = made["id"]
        q_id = _first_item(nid, notelib.one(store, nid)["body"], "choice")
        notesubs.subscribe(store, nid, "ag-33333333")
        notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
        notesubs.flush_due(store, now=_future_epoch(120.0))

        # Feed synthetic watchdog events for both notes-delivery files through the real handler.
        from watchdog.events import FileModifiedEvent
        for rel in (notesubs.SUBSCRIPTIONS_FILE, notesubs.DISPATCHES_FILE):
            handler.on_any_event(FileModifiedEvent(str(root / rel)))

        assert rebuilds[0] == 0
        assert cat.wakes == 0
    finally:
        handler.close()


def test_traversers_backup_project_delete_restore_note_archive_sync_and_log_privacy(tmp_path: Path, caplog) -> None:
    root = _setup_root(tmp_path)
    (root / "projects" / "beta").mkdir(parents=True)
    _make_chat(root, "beta", "cc-99999999")
    store = ViewStore(root)
    store.rebuild()

    made_a = _write_note(store)
    nid_a = made_a["id"]
    q_a = _first_item(nid_a, notelib.one(store, nid_a)["body"], "choice")
    notesubs.subscribe(store, nid_a, "ag-33333333")
    secret_comment = "PRIVATE_OPERATOR_TEXT_NEVER_IN_SPLOG_98765"
    notelib.mark(store, nid_a, {"item": q_a, "kind": "answer", "value": 0, "version": 1})
    notelib.comment(store, nid_a, {"item": q_a, "text": secret_comment})

    # Privacy check: sp.notesubs logs IDs only, NEVER operator text!
    with caplog.at_level(logging.INFO, logger="sp.notesubs"):
        assert len(notesubs.flush_due(store, now=_future_epoch(120.0))) == 2
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert nid_a in logged
    assert secret_comment not in logged

    # Note archive cancels pending acts while keeping sent history.
    made_arch = _write_note(store)
    nid_arch = made_arch["id"]
    q_arch = _first_item(nid_arch, notelib.one(store, nid_arch)["body"], "choice")
    notelib.mark(store, nid_arch, {"item": q_arch, "kind": "answer", "value": 1, "version": 1})
    notelib.archive(store, nid_arch, True)
    assert notesubs.flush_due(store, now=_future_epoch(240.0)) == []

    # Backup includes notes-delivery/*.csv.
    dest = tmp_path / "backups"
    arc = backup.create(root, dest, kind="manual")
    restored = tmp_path / "restored"
    backup.restore(dest, arc.name, restored)
    assert (restored / notesubs.SUBSCRIPTIONS_FILE).is_file()
    assert (restored / notesubs.DISPATCHES_FILE).is_file()

    # Project delete sweeps alpha's notes-delivery rows and project restore merges them back.
    made_b = notelib.write(store, {"agent_id": "cc-99999999", "project": "beta", "kind": "actions", "text": "# Beta\n\n- [ ] B1\n"})
    notesubs.subscribe(store, made_b["id"], "cc-99999999")
    store.rebuild()
    deleted = project_admin.delete_project_data(store, "alpha")
    sub_after_del = [r for r in notelib.read_rows(root / notesubs.SUBSCRIPTIONS_FILE) if r.get("note_id") == nid_a]
    assert sub_after_del == []
    assert any(r.get("note_id") == made_b["id"] for r in notelib.read_rows(root / notesubs.SUBSCRIPTIONS_FILE))
    project_admin.restore_project_archive(store, Path(deleted["trash"]))
    assert any(r.get("note_id") == nid_a for r in notelib.read_rows(root / notesubs.SUBSCRIPTIONS_FILE))
    assert any(r.get("note_id") == made_b["id"] for r in notelib.read_rows(root / notesubs.SUBSCRIPTIONS_FILE))

    # storage_sync recognizes conflict copies inside notes-delivery/.
    conflict = root / notesubs.FOLDER / "dispatches (conflicted copy 2026-12-18).csv"
    conflict.write_text("id\n", encoding="utf-8")
    assert storage_sync.conflict_copy(conflict) is True


def test_cross_project_member_flush_by_path_and_codex_confirmed_state(tmp_path: Path) -> None:
    """flush_due(data_root: Path) respects agent_memberships.csv for guest members,
    and _ledger_state keeps unconfirmed Codex thread wakes as 'sent' until codex_checked."""
    from backend import memberships

    root = _setup_root(tmp_path)
    (root / "projects" / "beta").mkdir(parents=True)
    _make_chat(root, "beta", "codex-44444444")
    memberships.write(root, "codex-44444444", "join", "alpha", actor="operator")
    store = ViewStore(root)
    store.rebuild()

    made = _write_note(store)
    nid = made["id"]
    q_id = _first_item(nid, notelib.one(store, nid)["body"], "choice")

    # Guest member from beta who joined alpha can subscribe and receives summary via flush_due(root: Path).
    notesubs.subscribe(store, nid, "codex-44444444")
    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    dispatched = notesubs.flush_due(root, now=_future_epoch(120.0))
    by_chat = {r["chat"]: r for r in dispatched}
    assert by_chat["codex-44444444"]["status"] == "sent"
    mid = by_chat["codex-44444444"]["msg_id"]

    # Unconfirmed Codex thread delivery (codex_thread set, codex_checked empty) stays 'sent', never 'received'.
    with msgledger.editing(root, "id=?", (mid,)) as rows:
        rows[0]["delivered_via"] = "codex"
        rows[0]["delivered_at"] = "2026-12-18T02:00:00"
        rows[0]["codex_thread"] = "thr_abc"
        rows[0]["codex_checked"] = ""
    st1 = notesubs.delivery_status(store, {nid})[nid]["items"][q_id]
    codex_entry1 = next(e for e in st1 if e["chat"] == "codex-44444444")
    assert codex_entry1["state"] == "sent"

    stamp_before = notelib.feed_stamp(store)
    msgledger.checked_absent(root, mid)
    st2 = notesubs.delivery_status(store, {nid})[nid]["items"][q_id]
    codex_entry2 = next(e for e in st2 if e["chat"] == "codex-44444444")
    assert codex_entry2["state"] == "received"
    assert codex_entry2["at"] == "2026-12-18T02:00:00"
    assert notelib.feed_stamp(store) != stamp_before


def test_crash_between_intent_and_primary_ledger_recovers_on_retry_without_ghosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash/OSError on queue_act or primary CSV write
    in notelib.comment and notelib.mark never loses confirmed acts on request_id retry,
    never emits ghost summaries for unconfirmed intents, and never sends historical acts."""
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    made = _write_note(store)
    nid = made["id"]
    q_id = _first_item(nid, notelib.one(store, nid)["body"], "choice")

    # Historical pre-upgrade comment written directly to CSV without an intent must never be sent.
    from backend.csvio import append_row as real_append
    real_append(root / notelib.COMMENTS_FILE, notelib.NOTE_COMMENT_COLUMNS, {
        "id": "nc_hist000001", "note_id": nid, "item": "", "text": "HISTORICAL_PRE_UPGRADE",
        "at": "2026-12-17T00:00:00", "version": "1", "section": "", "label": "",
    })

    # 1a. OSError inside notesubs.queue_act during comment(request_id="req-A"):
    #     must fail BEFORE writing COMMENTS_FILE so retry with same request_id queues & delivers.
    real_queue = notesubs.queue_act
    monkeypatch.setattr(notesubs, "queue_act", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        notelib.comment(store, nid, {"text": "Comment A", "request_id": "req-A"})
    assert not any(r.get("text") == "Comment A" for r in notelib.read_rows(root / notelib.COMMENTS_FILE))
    monkeypatch.setattr(notesubs, "queue_act", real_queue)

    notelib.comment(store, nid, {"text": "Comment A", "request_id": "req-A"})
    # Idempotent retry with same request_id returns existing and still delivers once.
    notelib.comment(store, nid, {"text": "Comment A", "request_id": "req-A"})
    res_a = notesubs.flush_due(root, now=_future_epoch(120.0))
    assert len(res_a) == 1
    msgs = msgledger.read_rows(root)
    assert len(msgs) == 1
    assert "Comment A" in msgs[0]["text"]
    assert "HISTORICAL_PRE_UPGRADE" not in msgs[0]["text"]

    # 1b. Crash AFTER intent written to dispatches.csv, BEFORE append_row(COMMENTS_FILE) succeeds:
    #     unconfirmed intent must emit 0 ghost summaries and show 0 pending UI items;
    #     retry with same request_id confirms and delivers exactly once.
    def fail_comment_csv(path: Path, cols, rec):
        if Path(path).name == notelib.COMMENTS_FILE:
            raise OSError("crash before comment csv")
        return real_append(path, cols, rec)

    monkeypatch.setattr(notelib, "append_row", fail_comment_csv)
    with pytest.raises(OSError):
        notelib.comment(store, nid, {"text": "Comment B", "request_id": "req-B"})
    monkeypatch.setattr(notelib, "append_row", real_append)

    assert notesubs.delivery_status(store, {nid})[nid]["items"].get(notesubs.NOTE_ITEM_KEY, [{}])[0].get("state") != "pending"
    assert notesubs.flush_due(root, now=_future_epoch(240.0)) == []
    assert len(msgledger.read_rows(root)) == 1

    notelib.comment(store, nid, {"text": "Comment B", "request_id": "req-B"})
    res_b = notesubs.flush_due(root, now=_future_epoch(360.0))
    assert len(res_b) == 1
    msgs = msgledger.read_rows(root)
    assert len(msgs) == 2
    assert "Comment B" in msgs[1]["text"]
    assert msgs[1]["text"].count("Comment B") == 1

    # 1c. Same crash gap on notelib.mark: unconfirmed mark intent emits 0 ghosts; retry delivers once.
    def fail_mark_csv(path: Path, cols, rec):
        if Path(path).name == notelib.MARKS_FILE:
            raise OSError("crash before mark csv")
        return real_append(path, cols, rec)

    monkeypatch.setattr(notelib, "append_row", fail_mark_csv)
    with pytest.raises(OSError):
        notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    monkeypatch.setattr(notelib, "append_row", real_append)

    assert notesubs.flush_due(root, now=_future_epoch(480.0)) == []
    assert len(msgledger.read_rows(root)) == 2

    notelib.mark(store, nid, {"item": q_id, "kind": "answer", "value": 0, "version": 1})
    res_m = notesubs.flush_due(root, now=_future_epoch(600.0))
    assert len(res_m) == 1
    assert len(msgledger.read_rows(root)) == 3


def test_crash_after_msgledger_record_before_sent_recovers_without_duplicating_with_new_act(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash after msgledger.record and before writing
    status='sent' to dispatches.csv, followed by a restart and a new act B before retry,
    must recover batch [A] under its original digest_key and deliver [B] alone (never [A, B])."""
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    made = _write_note(store)
    nid = made["id"]

    notelib.comment(store, nid, {"text": "First act ALPHA_1", "request_id": "req-1"})

    real_append = notesubs.append_row
    tripped = {"sent": False}

    def fail_on_sent(path: Path, cols, rec):
        if rec.get("status") == "sent" and not tripped["sent"]:
            tripped["sent"] = True
            raise OSError("simulated crash after msgledger.record before status=sent")
        return real_append(path, cols, rec)

    monkeypatch.setattr(notesubs, "append_row", fail_on_sent)
    with pytest.raises(OSError):
        notesubs.flush_due(root, now=_future_epoch(120.0))
    monkeypatch.setattr(notesubs, "append_row", real_append)

    # Message for A is already in msgledger, while dispatches.csv stopped at status='planned'.
    assert len(msgledger.read_rows(root)) == 1
    assert "First act ALPHA_1" in msgledger.read_rows(root)[0]["text"]

    # New act B arrives before the next flush (simulating restart + new operator act).
    notelib.comment(store, nid, {"text": "Second act BETA_2", "request_id": "req-2"})
    notesubs.flush_due(root, now=_future_epoch(240.0))

    msgs = msgledger.read_rows(root)
    assert len(msgs) == 2
    assert "First act ALPHA_1" in msgs[0]["text"]
    assert "Second act BETA_2" not in msgs[0]["text"]
    assert "Second act BETA_2" in msgs[1]["text"]
    assert "First act ALPHA_1" not in msgs[1]["text"]

    # Also test crash AFTER status='planned' and BEFORE msgledger.record, with act C arriving before retry.
    notelib.comment(store, nid, {"text": "Third act GAMMA_3", "request_id": "req-3"})
    real_record = msgledger.record
    tripped_rec = {"done": False}

    def fail_on_record(*a, **kw):
        if not tripped_rec["done"]:
            tripped_rec["done"] = True
            raise OSError("simulated crash after planned before msgledger.record")
        return real_record(*a, **kw)

    monkeypatch.setattr(msgledger, "record", fail_on_record)
    with pytest.raises(OSError):
        notesubs.flush_due(root, now=_future_epoch(360.0))
    monkeypatch.setattr(msgledger, "record", real_record)
    assert len(msgledger.read_rows(root)) == 2

    notelib.comment(store, nid, {"text": "Fourth act DELTA_4", "request_id": "req-4"})
    notesubs.flush_due(root, now=_future_epoch(480.0))

    msgs = msgledger.read_rows(root)
    assert len(msgs) == 4
    assert "Third act GAMMA_3" in msgs[2]["text"]
    assert "Fourth act DELTA_4" not in msgs[2]["text"]
    assert "Fourth act DELTA_4" in msgs[3]["text"]
    assert "Third act GAMMA_3" not in msgs[3]["text"]


def test_planned_replay_honors_unsubscribe_and_archive_unarchive_and_retry_uses_confirmed_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planned-batch replay recovery invariants:
    1. Unsubscribing after planned (before msgledger.record) closes the plan without sending
       on both first and second flush.
    2. Archiving then unarchiving after planned (before msgledger.record) honors the note-wide
       cancelled row and sends nothing on both first and second flush.
    3. A failed intent written >60s ago followed by a successful retry now uses the confirmed
       primary row's timestamp for the quiet window (+5s -> pending/0 sent, +61s -> sent)."""
    from backend.csvio import append_row as real_append

    # Case 1: unsubscribe between planned (OSError in msgledger.record) and retry.
    r1 = _setup_root(tmp_path / "case1")
    s1 = ViewStore(r1)
    s1.rebuild()
    nid1 = _write_note(s1)["id"]
    notelib.comment(s1, nid1, {"text": "Comment before unsub", "request_id": "req-u1"})

    real_record = msgledger.record
    monkeypatch.setattr(msgledger, "record", lambda *a, **kw: (_ for _ in ()).throw(OSError("record fail")))
    with pytest.raises(OSError):
        notesubs.flush_due(r1, now=_future_epoch(120.0))
    monkeypatch.setattr(msgledger, "record", real_record)
    assert msgledger.read_rows(r1) == []

    sub_out = notesubs.subscribe(s1, nid1, "cc-11111111", off=True)
    assert sub_out["subscribers"] == []
    assert notesubs.flush_due(r1, now=_future_epoch(240.0)) == []
    assert notesubs.flush_due(r1, now=_future_epoch(360.0)) == []
    assert msgledger.read_rows(r1) == []

    # Case 2: archive(True) then archive(False) between planned and retry.
    r2 = _setup_root(tmp_path / "case2")
    s2 = ViewStore(r2)
    s2.rebuild()
    nid2 = _write_note(s2)["id"]
    notelib.comment(s2, nid2, {"text": "Comment before archive", "request_id": "req-a1"})

    monkeypatch.setattr(msgledger, "record", lambda *a, **kw: (_ for _ in ()).throw(OSError("record fail")))
    with pytest.raises(OSError):
        notesubs.flush_due(r2, now=_future_epoch(120.0))
    monkeypatch.setattr(msgledger, "record", real_record)
    assert msgledger.read_rows(r2) == []

    notelib.archive(s2, nid2, True)
    notelib.archive(s2, nid2, False)
    assert notesubs.flush_due(r2, now=_future_epoch(240.0)) == []
    assert notesubs.flush_due(r2, now=_future_epoch(360.0)) == []
    assert msgledger.read_rows(r2) == []

    # Case 3: failed intent >60s old, retried now -> quiet window starts from confirmed row's `at`.
    r3 = _setup_root(tmp_path / "case3")
    s3 = ViewStore(r3)
    s3.rebuild()
    nid3 = _write_note(s3)["id"]

    old_iso = (datetime.now() - timedelta(seconds=180)).isoformat(timespec="seconds")
    now_dt = datetime.now()
    fresh_iso = now_dt.isoformat(timespec="seconds")

    monkeypatch.setattr(notelib, "now_iso", lambda: old_iso)
    monkeypatch.setattr(
        notelib,
        "append_row",
        lambda path, cols, rec: (_ for _ in ()).throw(OSError("fail comment csv"))
        if Path(path).name == notelib.COMMENTS_FILE else real_append(path, cols, rec),
    )
    with pytest.raises(OSError):
        notelib.comment(s3, nid3, {"text": "Retried comment", "request_id": "req-t1"})
    monkeypatch.setattr(notelib, "append_row", real_append)

    monkeypatch.setattr(notelib, "now_iso", lambda: fresh_iso)
    notelib.comment(s3, nid3, {"text": "Retried comment", "request_id": "req-t1"})

    # +5s after confirmed row: still within quiet window -> 0 sent, UI shows pending.
    t_confirmed = datetime.fromisoformat(fresh_iso).timestamp()
    assert notesubs.flush_due(r3, now=t_confirmed + 5.0) == []
    assert msgledger.read_rows(r3) == []
    st_pending = notesubs.delivery_status(s3, {nid3})[nid3]["items"][notesubs.NOTE_ITEM_KEY]
    assert st_pending[0]["state"] == "pending"

    # +61s after confirmed row: quiet window elapsed -> sent once.
    res = notesubs.flush_due(r3, now=t_confirmed + 61.0)
    assert len(res) == 1
    assert len(msgledger.read_rows(r3)) == 1
    assert "Retried comment" in msgledger.read_rows(r3)[0]["text"]


def test_delivery_status_batch_matches_single_pass_reference_across_all_edge_cases(tmp_path: Path) -> None:
    """Single-pass delivery_status must match per-note reference evaluation
    across unsubscribes, archived chats, non-members, closed/archived tasks,
    owner changes in task_agent_state.csv, pending acts, and sent/received/read messages."""
    root = _setup_root(tmp_path)
    (root / "projects" / "beta").mkdir(parents=True)
    _make_chat(root, "alpha", "cc-44444444", archived=True)
    _make_chat(root, "beta", "cc-55555555")
    _make_chat(root, "alpha", "codex-66666666")

    # Open task (with owner transfer), done task, archived task.
    (root / "tasks.csv").write_text(
        "id,title,status,project,agent_id,agent_done_by,archived_at\n"
        "tk_10000001,Open transfer,doing,alpha,cc-22222222,,\n"
        "tk_10000002,Closed work,done,alpha,cc-22222222,codex-66666666,\n"
        "tk_10000003,Archived work,todo,alpha,cc-22222222,,2026-12-18T12:00:00\n",
        encoding="utf-8",
    )
    # Owner transferred from cc-22222222 -> ag-33333333, followed by a blank-owner row that must not erase it.
    (root / "task_agent_state.csv").write_text(
        "task_id,owner_agent,agent_id\n"
        "tk_10000001,cc-22222222,cc-22222222\n"
        "tk_10000001,ag-33333333,ag-33333333\n"
        "tk_10000001,,\n",
        encoding="utf-8",
    )
    store = ViewStore(root)
    store.rebuild()

    # Note B first (so flush_due only dispatches Note B, leaving Note A/C/E pending):
    # closed task (no task auto-subs) + sent items in sent, received, and read states.
    note_b = _write_note(store, agent_id="cc-11111111", task_id="tk_10000002")["id"]
    notesubs.subscribe(store, note_b, "codex-66666666")
    b_full = notelib.one(store, note_b)
    q_b = _first_item(note_b, b_full["body"], "choice")
    k_b = _first_item(note_b, b_full["body"], "check")
    notelib.mark(store, note_b, {"item": q_b, "kind": "answer", "value": 0, "version": 1})
    sent_q = notesubs.flush_due(store, now=_future_epoch(120.0))
    assert len(sent_q) == 2
    by_chat_q = {r["chat"]: r["msg_id"] for r in sent_q}
    # Mark one message as read, one as received via terminal landing.
    with msgledger.editing(root, "id=?", (by_chat_q["cc-11111111"],)) as rows:
        rows[0]["read_at"] = "2026-12-18T12:05:00"
    with msgledger.editing(root, "id=?", (by_chat_q["codex-66666666"],)) as rows:
        rows[0]["delivered_via"] = "terminal"
        rows[0]["landed_at"] = "2026-12-18T12:04:00"
    # Second act stays in plain "sent" state.
    notelib.mark(store, note_b, {"item": k_b, "kind": "tick", "value": True, "version": 1})
    sent_k = notesubs.flush_due(store, now=_future_epoch(240.0))
    assert len(sent_k) == 2

    # Note A: open task with owner transfer + unsubscribe cc-22222222 + archived subscriber + pending comment.
    note_a = _write_note(store, agent_id="cc-11111111", task_id="tk_10000001")["id"]
    notesubs.subscribe(store, note_a, "cc-22222222", off=True)
    notesubs.subscribe(store, note_a, "cc-44444444")
    notelib.comment(store, note_a, {"text": "Pending on note A", "request_id": "req-eq-a"})

    # Note C: archived task + non-member (beta-only) manually present in subscriptions.csv + pending tick.
    note_c = _write_note(store, agent_id="cc-11111111", task_id="tk_10000003")["id"]
    notesubs.append_row(root / notesubs.SUBSCRIPTIONS_FILE, notesubs.SUBSCRIPTION_COLUMNS, {
        "id": "ns_nonmember01", "note_id": note_c, "chat": "cc-55555555",
        "source": "manual", "created_at": "2026-12-18T11:00:00", "off_at": "",
    })
    c_full = notelib.one(store, note_c)
    k_c = _first_item(note_c, c_full["body"], "check")
    notelib.mark(store, note_c, {"item": k_c, "kind": "tick", "value": True, "version": 1})

    # Note D: no pending acts and no dispatches — must still report full subscribers list.
    note_d = _write_note(store, agent_id="cc-11111111", task_id="tk_10000001")["id"]

    # Note E: pending tick toggled on then off before send -> collapsed to no pending entry.
    note_e = _write_note(store, agent_id="cc-11111111")["id"]
    e_full = notelib.one(store, note_e)
    k_e = _first_item(note_e, e_full["body"], "check")
    notelib.mark(store, note_e, {"item": k_e, "kind": "tick", "value": True, "version": 1})
    notelib.mark(store, note_e, {"item": k_e, "kind": "tick", "value": False, "version": 1})

    all_ids = {note_a, note_b, note_c, note_d, note_e}
    batch_store = notesubs.delivery_status(store, all_ids)
    batch_path = notesubs.delivery_status(root, all_ids)
    feed_delivery = notelib.feed(store)["delivery"]

    # Reference per-note calculation without any batch pre-reads.
    expected = {nid: notesubs.delivery_status(store, {nid})[nid] for nid in all_ids}
    assert batch_store == expected
    assert batch_path == expected
    assert feed_delivery == expected

    # Spot-check key invariants explicitly.
    # Note A: author + transferred owner ag-33333333 + archived cc-44444444 (cc-22222222 unsubscribed).
    assert batch_store[note_a]["subscribers"] == ["ag-33333333", "cc-11111111", "cc-44444444"]
    # Pending excludes archived cc-44444444.
    assert [e["chat"] for e in batch_store[note_a]["items"][notesubs.NOTE_ITEM_KEY]] == ["ag-33333333", "cc-11111111"]
    # Note B: closed task excluded cc-22222222; live states reflect read / received / sent.
    assert batch_store[note_b]["subscribers"] == ["cc-11111111", "codex-66666666"]
    states_q = {e["chat"]: e["state"] for e in batch_store[note_b]["items"][q_b]}
    assert states_q == {"cc-11111111": "read", "codex-66666666": "received"}
    states_k = {e["chat"]: e["state"] for e in batch_store[note_b]["items"][k_b]}
    assert states_k == {"cc-11111111": "sent", "codex-66666666": "sent"}
    # Note C: non-member appears in subscribers but is excluded from pending.
    assert batch_store[note_c]["subscribers"] == ["cc-11111111", "cc-55555555"]
    assert [e["chat"] for e in batch_store[note_c]["items"][k_c]] == ["cc-11111111"]
    # Note D: no pending acts, still has full subscribers list.
    assert batch_store[note_d]["subscribers"] == ["ag-33333333", "cc-11111111", "cc-22222222"]
    assert batch_store[note_d]["items"] == {}
    # Note E: toggled on-then-off collapsed to empty items.
    assert batch_store[note_e]["items"] == {}


def test_delivery_status_and_feed_do_constant_file_reads_for_many_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For N notes in a feed, delivery_status reads each CSV once, uses one
    msgledger.find_many call, and evaluates chat_meta at most once per unique
    subscriber of pending notes (never per note without pending acts)."""
    root = _setup_root(tmp_path)
    task_lines = ["id,title,status,project,agent_id,archived_at"]
    state_lines = ["task_id,owner_agent,agent_id"]
    for i in range(10):
        tid = f"tk_200000{i:02d}"
        task_lines.append(f"{tid},Task {i},doing,alpha,cc-22222222,")
        state_lines.append(f"{tid},ag-33333333,ag-33333333")
    (root / "tasks.csv").write_text("\n".join(task_lines) + "\n", encoding="utf-8")
    (root / "task_agent_state.csv").write_text("\n".join(state_lines) + "\n", encoding="utf-8")

    store = ViewStore(root)
    store.rebuild()

    note_ids: list[str] = []
    for i in range(25):
        tid = f"tk_200000{i % 10:02d}"
        nid = _write_note(store, agent_id="cc-11111111", task_id=tid)["id"]
        note_ids.append(nid)

    # Give 4 notes sent dispatches and 2 notes pending comments sharing subscribers.
    for nid in note_ids[:4]:
        notelib.comment(store, nid, {"text": f"Sent comment on {nid}", "request_id": f"req-s-{nid}"})
    assert len(notesubs.flush_due(store, now=_future_epoch(120.0))) == 12
    for nid in note_ids[4:6]:
        notelib.comment(store, nid, {"text": f"Pending comment on {nid}", "request_id": f"req-p-{nid}"})

    counts = {"read_rows": 0, "chat_meta": 0, "find": 0, "find_many": 0}
    real_read_rows, real_read_task_row = notesubs.read_rows, notesubs.read_task_row
    real_chat_meta = notesubs.msgdeliver.chat_meta
    real_find = msgledger.find
    real_find_many = msgledger.find_many

    def spy_read_rows(path: Path, *args, **kwargs):
        counts["read_rows"] += 1
        return real_read_rows(path, *args, **kwargs)

    def spy_read_task_row(*args, **kwargs):
        counts["read_rows"] += 1  # one task's row costs a read of the whole file
        return real_read_task_row(*args, **kwargs)

    def spy_chat_meta(data_root: Path, agent_id: str):
        counts["chat_meta"] += 1
        return real_chat_meta(data_root, agent_id)

    def spy_find(*args, **kwargs):
        counts["find"] += 1
        return real_find(*args, **kwargs)

    def spy_find_many(*args, **kwargs):
        counts["find_many"] += 1
        return real_find_many(*args, **kwargs)

    monkeypatch.setattr(notesubs, "read_rows", spy_read_rows)
    monkeypatch.setattr(notesubs, "read_task_row", spy_read_task_row)
    monkeypatch.setattr(notesubs.msgdeliver, "chat_meta", spy_chat_meta)
    monkeypatch.setattr(msgledger, "find", spy_find)
    monkeypatch.setattr(msgledger, "find_many", spy_find_many)

    feed = notelib.feed(store)
    assert len(feed["notes"]) == 25
    assert len(feed["delivery"]) == 25
    # Constant reads inside notesubs (dispatches, marks, comments, subscriptions, tasks, task_agent_state = 6).
    assert counts["read_rows"] <= 6, counts
    assert counts["find"] == 0, counts
    assert counts["find_many"] == 1, counts
    # Only the 3 unique subscribers of the 2 pending notes are checked via chat_meta (once each).
    assert counts["chat_meta"] == 3, counts
    # Notes without pending acts still keep their full subscribers list.
    assert feed["delivery"][note_ids[-1]]["subscribers"] == ["ag-33333333", "cc-11111111", "cc-22222222"]


def test_note_full_captures_notes_revision_before_reading_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/notes/{id}/full must capture feed_stamp BEFORE reading N.one
    (matching /api/notes/feed) so a concurrent write after the read cannot stamp
    a newer notes_revision onto an older snapshot."""
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]

    order: list[str] = []
    real_stamp = notelib.feed_stamp
    real_one = notelib.one

    def spy_stamp(s: ViewStore) -> str:
        order.append("stamp")
        return real_stamp(s)

    def spy_one(s: ViewStore, note_id: str, v: int | None = None) -> dict:
        order.append("one")
        out = real_one(s, note_id, v)
        # Simulate a concurrent write landing after N.one read the note.
        notelib.comment(s, note_id, {"text": "Concurrent write after read", "request_id": "req-race-full"})
        return out

    monkeypatch.setattr(notelib, "feed_stamp", spy_stamp)
    monkeypatch.setattr(notelib, "one", spy_one)

    stamp_before = real_stamp(store)
    from backend.routers import notes as notes_router
    full = notes_router.note_full(nid, None, store)
    stamp_after = real_stamp(store)

    assert order == ["stamp", "one"], order
    assert full["notes_revision"] == stamp_before
    assert full["notes_revision"] != stamp_after


@pytest.mark.parametrize("case", ["closed", "hidden", "forgotten", "restart"])
def test_note_reader_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Run the server's message loop with virtual sleeps and real locks, HTTP and ledger."""
    import asyncio
    from types import SimpleNamespace

    from backend import msgdeliver, server

    root = _setup_root(tmp_path)
    app = create_app(data_root=root, watch=False, run_monitor=False)
    client = TestClient(app)
    client.cookies.set(*server.operator_cookie(app))
    nid = _write_note(app.state.store)["id"]
    url = f"/api/notes/{nid}/visible"
    marker = root / notesubs.READERS_FILE
    assert client.post(url, json={"time": "９"}).status_code == 422
    assert client.post(url, json={"agent_id": "cc-synthetic"}).status_code >= 400
    assert client.post("/api/notes/nt_missing/visible", json={}).status_code == 404
    assert not marker.exists()

    first = notelib.comment(app.state.store, nid, {"text": "First detail."})
    last = notelib.comment(app.state.store, nid, {"text": "Another detail."})
    started = datetime.fromisoformat(last["comment"]["at"]).timestamp()
    assert first["comment"]["id"] != last["comment"]["id"]
    now = started
    left = started if case == "closed" else started + 12
    due = started + 420 if case == "forgotten" else left + 10

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now, tz)

    monkeypatch.setattr(notesubs, "datetime", Clock)
    assert client.post(url, json={}).status_code == 204
    assert backup._excluded(Path(notesubs.READERS_FILE))
    if case != "closed":
        now = left
        assert client.post(url, json={}).status_code == 204
    if case == "restart":
        client.close()
        app = create_app(data_root=root, watch=False, run_monitor=False)

    class Finished(Exception):
        pass

    async def sleep(delay: float) -> None:
        nonlocal now
        if now >= due + 4:
            raise Finished
        assert 0 < delay <= 3
        now += delay
        if case == "forgotten":
            notesubs.reader_pulse(app.state.store, nid)

    seen: list[float] = []

    def delivered(folder: Path) -> int:
        if msgledger.read_rows(folder):
            seen.append(now)
        return 0

    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(
        sleep=sleep, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(msgdeliver, "retry_waiting", delivered)
    with pytest.raises(Finished):
        asyncio.run(server._message_loop(app))
    assert seen[0] == due
    rows = msgledger.read_rows(root)
    assert len(rows) == 1
    assert "First detail." in rows[0]["text"] and "Another detail." in rows[0]["text"]
    client.close()


def test_reader_pulses_expire_independently_and_recover_after_damage(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    app = create_app(data_root=root, watch=False, run_monitor=False)
    store = app.state.store
    first, second = (_write_note(store, text=f"# Review {i}")["id"] for i in range(2))
    marker = root / notesubs.READERS_FILE
    notesubs.reader_pulse(store, first)
    notesubs.reader_pulse(store, second)
    saved = json.loads(marker.read_bytes())
    assert set(saved) == {first, second}
    saved[first] -= 20
    marker.write_text(json.dumps(saved), encoding="utf-8")
    notesubs.reader_pulse(store, second)
    assert set(json.loads(marker.read_bytes())) == {second}
    marker.write_bytes(b"{")
    assert not notesubs._readers(root, datetime.now().timestamp())
    notesubs.reader_pulse(store, first)
    assert set(json.loads(marker.read_bytes())) == {first}


@needs_closed_folders
def test_an_answer_waits_while_the_folder_of_its_chat_is_closed_and_is_sent_once(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]
    item = _first_item(nid, notelib.one(store, nid)["body"], "choice")
    notelib.mark(store, nid, {"item": item, "kind": "answer", "value": 1, "version": 1})
    ledger = root / notesubs.DISPATCHES_FILE
    queued = ledger.read_bytes()
    with closed_folder(root / "projects" / "alpha"):
        for later in (120.0, 600.0):
            assert notesubs.flush_due(root, now=_future_epoch(later)) == []
        assert ledger.read_bytes() == queued, "nothing is written off"
        assert [e["state"] for e in notesubs.delivery_status(root, {nid})[nid]["items"][item]] == ["pending"]
    for later in (720.0, 840.0):
        notesubs.flush_due(root, now=_future_epoch(later))
    assert [(m["to_agent"], "JSON Lines" in m["text"]) for m in msgledger.read_rows(root)] == [("cc-11111111", True)]


@needs_closed_folders
def test_a_batch_planned_before_the_folder_closed_is_sent_once_and_as_planned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _setup_root(tmp_path)
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]
    notelib.comment(store, nid, {"text": "First act ALPHA_1", "request_id": "req-1"})

    def crash(*_a: object, **_kw: object) -> None:
        raise OSError("stopped before the message was written")

    with monkeypatch.context() as patch:
        patch.setattr(msgledger, "record", crash)
        with pytest.raises(OSError):
            notesubs.flush_due(root, now=_future_epoch(120.0))
    notelib.comment(store, nid, {"text": "Second act BETA_2", "request_id": "req-2"})
    # It opens between the look at the planned batch and the look at the new act.
    seen: list[bool] = []

    def once(_root: Path, _agent: str) -> bool:
        seen.append(True)
        (root / "projects" / "alpha").chmod(0o755)
        return True

    with closed_folder(root / "projects" / "alpha"), monkeypatch.context() as patch:
        patch.setattr(chatstore, "may_have_chat", once)
        notesubs.flush_due(root, now=_future_epoch(240.0))
        assert seen == [True] and msgledger.read_rows(root) == []
    for later in (360.0, 480.0):
        notesubs.flush_due(root, now=_future_epoch(later))
    texts = [m["text"] for m in msgledger.read_rows(root)]
    assert ["ALPHA_1" in t for t in texts] == [True, False] and ["BETA_2" in t for t in texts] == [False, True]


@needs_closed_folders
def test_only_the_chat_in_the_closed_folder_is_shown_as_pending(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    _make_chat(root, "beta", "cc-44444444")
    memberships.write(root, "cc-44444444", "join", "alpha")
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]
    notesubs.subscribe(store, nid, "cc-44444444")
    item = _first_item(nid, notelib.one(store, nid)["body"], "choice")

    def states() -> dict[str, str]:
        return {e["chat"]: e["state"] for e in notesubs.delivery_status(root, {nid})[nid]["items"][item]}

    notelib.mark(store, nid, {"item": item, "kind": "answer", "value": 1, "version": 1})
    assert states() == {"cc-11111111": "pending", "cc-44444444": "pending"}
    with closed_folder(root / "projects" / "beta"):
        for later in (120.0, 240.0):
            notesubs.flush_due(root, now=_future_epoch(later))
        assert [m["to_agent"] for m in msgledger.read_rows(root)] == ["cc-11111111"]
        assert states() == {"cc-11111111": "sent", "cc-44444444": "pending"}
        # Another answer to the same item: now both wait for the newer one.
        notelib.mark(store, nid, {"item": item, "kind": "answer", "value": 0, "version": 1})
        assert states() == {"cc-11111111": "pending", "cc-44444444": "pending"}
    notesubs.flush_due(root, now=_future_epoch(600.0))
    assert states() == {"cc-11111111": "sent", "cc-44444444": "sent"}
    assert sorted(m["to_agent"] for m in msgledger.read_rows(root)) == ["cc-11111111", "cc-11111111", "cc-44444444"]


@needs_closed_folders
@pytest.mark.parametrize("closed", ["one of its two folders", "its description"])
def test_an_answer_waits_for_a_chat_that_is_seen_only_in_part(tmp_path: Path, closed: str) -> None:
    root = _setup_root(tmp_path)
    if closed == "one of its two folders":
        _make_chat(root, "beta", "cc-11111111")
        shut = root / "projects" / "alpha"
    else:
        shut = root / "projects" / "alpha" / "chats" / "cc-11111111" / "meta.json"
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]
    notelib.comment(store, nid, {"text": "Synthetic remark", "request_id": "req-1"})
    with closed_folder(shut):
        store.rebuild()
        for target in (root, store):
            assert notesubs.flush_due(target, now=_future_epoch(120.0)) == []
    store.rebuild()
    notesubs.flush_due(store, now=_future_epoch(240.0))
    assert [m["to_agent"] for m in msgledger.read_rows(root)] == ["cc-11111111"]


@needs_closed_folders
def test_a_choice_taken_back_does_not_turn_a_sent_remark_into_a_pending_one(tmp_path: Path) -> None:
    root = _setup_root(tmp_path)
    _make_chat(root, "beta", "cc-44444444")
    memberships.write(root, "cc-44444444", "join", "alpha")
    store = ViewStore(root)
    store.rebuild()
    nid = _write_note(store)["id"]
    notesubs.subscribe(store, nid, "cc-44444444")
    item = _first_item(nid, notelib.one(store, nid)["body"], "choice")
    with closed_folder(root / "projects" / "beta"):
        notelib.comment(store, nid, {"item": item, "text": "Synthetic remark", "request_id": "req-1"})
        notesubs.flush_due(root, now=_future_epoch(120.0))
        notelib.mark(store, nid, {"item": item, "kind": "answer", "value": 1, "version": 1})
        notelib.mark(store, nid, {"item": item, "kind": "answer", "value": None, "version": 1})
        notesubs.flush_due(root, now=_future_epoch(600.0))
        states = {e["chat"]: e["state"] for e in notesubs.delivery_status(root, {nid})[nid]["items"][item]}
        assert states == {"cc-11111111": "sent", "cc-44444444": "pending"}
        assert len(msgledger.read_rows(root)) == 1
