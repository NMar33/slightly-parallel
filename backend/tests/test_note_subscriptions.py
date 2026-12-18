"""Tests for note subscriptions and automatic summary delivery (tk_254d4cbc, Branch I).

Covers every guarantee invariant on invented records:
- auto-subscription (author + task active chat) and explicit note_subscribe {id, off?};
- quiet window (60s), full-block context, rapid-edit dedup, and reply_to amendments;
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

from backend import backup, chatstore, msgledger, notelib, notesubs, project_admin, storage_sync, watcher
from backend.db import ViewStore
from backend.server import create_app


def _make_chat(root: Path, project: str, agent_id: str, *, archived: bool = False) -> Path:
    folder = root / chatstore.PROJECTS / project / chatstore.CHATS / agent_id
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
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

        # Honest status (tk_a2eb3e26): terminal delivery with empty landed_at MUST still show "sent", NOT "received"!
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
        assert not watcher.DebouncedHandler._relevant(root / notesubs.DISPATCHES_FILE, root)
        assert not watcher.DebouncedHandler._relevant(root / notesubs.SUBSCRIPTIONS_FILE, root)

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
