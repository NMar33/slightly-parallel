"""Synthetic SP actors and terminal with the real message ledger."""
import subprocess
import sys
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend import app_settings, clocktime, messagedb, msgdeliver, msgledger as ledger, termlib
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401

SID = "t00000001"


@pytest.fixture
def modes(world):  # noqa: F811
    root = world.data_root
    app_settings.save(root, {SETTING: True})
    with Store.open(root, "operator", write=True) as store:
        team = store.add(c.Team, "create", projects=["app"], name="Atlas")

    def send(delivery):
        return ledger.record(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Sol",
                             delivery=delivery, team_id=team.id, return_key="Vega")

    def grant(**options):
        with Store.open(root, "operator", write=True) as store:
            return store.add(c.Grant, "grant", issuer="operator", agent_id=ATLAS, session_ref="Atlas",
                             actions=["hard"], scope=c.Scope(projects=["app"], team_ids=[team.id]), **options)

    return SimpleNamespace(root=root, send=send, grant=grant)


@contextmanager
def journal_writer(root):
    from backend import csvio

    lock = csvio.lock_path(root / "agentops" / "commands.csv")
    command = """import sys
from backend import file_safety
with file_safety.acquire_flock(sys.argv[1]):
    print('held', flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen([sys.executable, "-c", command, str(lock)], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdout and child.stdin
        try:
            assert child.stdout.readline().strip() == "held"
            yield
        finally:
            child.stdin.close()
            assert child.wait(timeout=10) == 0


def test_writer_contention_is_retryable(modes, monkeypatch):
    from backend import file_safety

    monkeypatch.setattr(file_safety, "FILE_LOCK_TIMEOUT_S", 0.02)
    with journal_writer(modes.root), pytest.raises(ledger.HardDenied):
        modes.send("hard")
    modes.grant()
    with journal_writer(modes.root), pytest.raises(ledger.SendRefused, match="journal busy") as error:
        modes.send("hard")
    assert not isinstance(error.value, ledger.HardDenied)
    assert not ledger.read_rows(modes.root)
    message, replay = modes.send("hard")
    assert not replay and modes.send("hard") == (message, True)
    with journal_writer(modes.root):
        assert not ledger.waiting(modes.root)
        assert ledger.find(modes.root, message["id"])["wait_reason"] == "hard_busy"
    assert [m["id"] for m in ledger.waiting(modes.root)] == [message["id"]]
    assert len(ledger.read_rows(modes.root)) == 1


def test_team_off_keeps_modes_separate(modes, monkeypatch):
    modes.grant()
    root = modes.root
    hard, _ = modes.send("hard")
    soft, _ = ledger.record(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Vega", delivery="soft")
    app_settings.save(root, {SETTING: False})
    plain = ledger.add(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Astra")
    assert [m["id"] for m in ledger.waiting(root)] == [plain["id"]]
    assert ledger.find(root, hard["id"])["wait_reason"] == "hard_unavailable"
    future = ledger._shared.now_epoch() + 3600
    monkeypatch.setattr(ledger._shared, "now_epoch", lambda: future)
    assert {m["id"] for m in ledger.claim_wait_notices(root, ATLAS)} == {plain["id"], hard["id"]}
    assert {m["id"] for m in ledger.inbox(root, NOVA)["unread"]} == {plain["id"], hard["id"], soft["id"]}


@pytest.mark.parametrize("hook", [True, False])
def test_soft_waits_for_natural_read(modes, hook):
    root = modes.root
    message, reused = modes.send("soft")
    mid = message["id"]
    assert not reused and modes.send("soft")[1]
    with pytest.raises(ValueError):
        modes.send("hard")
    assert not ledger.waiting(root, now=ledger._shared.now_dt() + timedelta(days=2))
    assert not ledger.stop_waiting(root, NOVA) and not ledger.stop_notice(root, NOVA)
    assert not ledger.claim_terminal(root, mid, SID)
    assert not ledger.claim_codex(root, mid, "Nova")
    assert not msgdeliver.try_delivery(root, mid)[0]
    assert not ledger.find(root, mid)["delivered_via"]
    if hook:
        assert [m["id"] for m in ledger.claim_for_hook(root, NOVA)] == [mid]
    assert [m["id"] for m in ledger.inbox(root, NOVA)["unread"]] == [mid]
    assert not ledger.claim_for_hook(root, NOVA) and not ledger.inbox(root, NOVA)["unread"]


def test_hard_expiry_and_replay(modes, monkeypatch):
    root = modes.root
    with pytest.raises(ledger.HardDenied):
        modes.send("hard")
    assert not ledger.read_rows(root)
    end = clocktime.now() + timedelta(hours=1)
    modes.grant(expires_at=end)
    message, reused = modes.send("hard")
    assert not reused
    mid = message["id"]
    guard = ledger.WakeGuard()
    ledger.find(root, mid, guard)
    assert guard.allowed(root) and not ledger.claim_codex(root, mid, "Nova")
    assert not ledger.stop_notice(root, NOVA)
    monkeypatch.setattr(clocktime, "now", lambda: end)
    assert not guard.allowed(root) and not ledger.claim_terminal(root, mid, SID)
    assert modes.send("hard")[1] and len(ledger.read_rows(root)) == 1
    modes.grant()
    assert guard.allowed(root)
    assert ledger.inbox(root, NOVA)["unread"][0]["id"] == mid


@pytest.mark.parametrize("action", ["idle", "editing", "busy", "question", "changed", "revoke"])
def test_recheck_before_submit(modes, monkeypatch, action):
    root = modes.root
    grant = modes.grant()
    message, _ = modes.send("hard")
    mid = message["id"]
    pane = dict(id="%1", session="$1", pid="300", fg="agy", dead="0", active="1", window_active="1",
                linked="0", sync="0", input_off="0", in_mode="0", cursor_x="2", cursor_y="2",
                width="80", attached="0", clients="")
    meta = dict(tool="antigravity", terminal=SID, pending_turn=1, agent_id=NOVA, session_ref="Nova")
    from backend.agentops import access

    monkeypatch.setattr(msgdeliver, "close_stuck_turn", lambda *_: pytest.fail("closed unfinished turn"))
    monkeypatch.setattr(msgdeliver.stall, "stuck_turn", lambda *_: pytest.fail("attempted stale turn recovery"))
    member = access.member
    monkeypatch.setattr(access, "member", lambda view, agent, project:
                        meta if agent == NOVA and project == "app" else member(view, agent, project))
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _, agent: meta if agent == NOVA else
                        {"agent_id": ATLAS, "session_ref": "Atlas"})
    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(termlib, "get", lambda *_: {"id": SID, "backend": "tmux"})
    monkeypatch.setattr(termlib, "startup_for_agent", lambda *_: None)
    monkeypatch.setattr(termlib, "operator_editing", lambda *_: action == "editing")
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda *_: True)
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_: pane)
    submitted = []
    monkeypatch.setattr(msgdeliver, "_submit", lambda *args: submitted.append(args[-1]) is None)
    monkeypatch.setattr(termlib, "tmux", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    reads = []
    rule = "─" * 50

    def read(_, *args):
        screen = f"Sol\n{rule}\n> \n{rule}\n"
        if "-S" in args:
            screen = "\n".join(screen.split("\n")[2:])
        else:
            reads.append(1)
            if len(reads) == 2:
                if action == "changed":
                    screen = screen.replace("Sol", "Vega")
                if action == "question":
                    screen = f"How's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}"
                if action == "busy":
                    screen += "esc to cancel"
                if action == "revoke":
                    with Store.open(root, "operator", write=True) as store:
                        store.edit(grant, "revoke", revoked_at=c.timestamp())
        return SimpleNamespace(returncode=0, stdout=screen)

    monkeypatch.setattr(termlib, "tmux_read", read)
    sent, reason = msgdeliver.try_delivery(root, mid)
    assert sent == (action == "idle"), reason
    assert len(submitted) == int(sent)
    assert not msgdeliver._hard_target.get()
    assert meta["pending_turn"] == 1
    assert bool(ledger.find(root, mid)["delivered_via"]) == sent
    if sent:
        assert not msgdeliver.try_delivery(root, mid)[0] and len(submitted) == 1
    if action != "editing":
        assert len(reads) == 2


def test_no_force_clear_when_draft_cannot_be_saved(modes, monkeypatch):
    from backend import draftdelivery

    modes.grant()
    row, _ = modes.send("hard")
    pane = dict(id="%1", session="$1", pid="300", fg="agy", clients="", draft_row="Vega")
    monkeypatch.setattr(msgdeliver, "_check", lambda *a, **kw: (SID, None, msgdeliver.WHY_INPUT))
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *a, **kw: pane)
    monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_: None)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_: None)
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_: True)
    monkeypatch.setattr(msgdeliver, "_clear_composer_force", lambda *_: pytest.fail("forced"))
    monkeypatch.setattr(msgdeliver, "_submit", lambda *_: pytest.fail("submitted over draft"))
    monkeypatch.setattr(termlib, "tmux", lambda *_a, **_kw: pytest.fail("changed draft"))
    assert not msgdeliver._try_in_pane(modes.root, SID, row["id"])[0]
    assert not draftdelivery.saved(modes.root, SID)
    assert not ledger.find(modes.root, row["id"])["delivered_via"]


def legacy_database(source, monkeypatch):
    source.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(messagedb, "_ensure_delivery_columns", lambda db: None)
        messagedb.initialize(source)


def test_v1_database_and_sqlite_only_backup(tmp_path, monkeypatch):
    source, restored = tmp_path / "Atlas", tmp_path / "Nova"
    legacy_database(source, monkeypatch)
    restored.mkdir()
    row, _ = ledger.record(source, project="app", from_agent=ATLAS, to_agent=NOVA, text="Sol")
    messagedb.backup(source / messagedb.NAME, restored / messagedb.NAME)
    for root in (source, restored):
        with messagedb.connection(root) as db:
            assert "delivery" not in db.execute("SELECT * FROM messages").fetchone().keys()
        if root == source:
            messagedb.initialize(root)
        else:
            messagedb.check_snapshot(root)
            staged = (root / messagedb.NAME).read_bytes()
            with messagedb.restoring(root) as reopen, reopen():
                assert ledger.find(root, row["id"]) == row
            assert (root / messagedb.NAME).read_bytes() == staged
        with messagedb.connection(root) as db:
            version = db.execute("PRAGMA schema_version").fetchone()[0]
            assert tuple(db.execute("SELECT delivery, team_id FROM messages").fetchone()) == ("normal", "")
        messagedb.initialize(root)
        messagedb.check_snapshot(root)
        with messagedb.connection(root) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            assert db.execute("PRAGMA schema_version").fetchone()[0] == version
        ledger.record(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Vega", delivery="soft")
        assert [m["text"] for m in ledger.claim_for_hook(root, NOVA)] == ["Sol", "Vega"]


@pytest.mark.parametrize("delivery", ["soft", "hard"])
def test_waiting_mode(modes, monkeypatch, delivery):
    monkeypatch.setenv("SP_NOW", "2030-01-01T01:00:00")
    modes.grant()
    message, _ = modes.send(delivery)
    monkeypatch.setenv("SP_NOW", "2030-01-01T01:10:00")
    view, = ledger.waiting_messages(modes.root)
    assert view["id"] == message["id"] and view["delivery"] == delivery
    assert "text" not in view and "team_id" not in view
    detail, thread = ledger.thread(modes.root, message["id"])
    assert detail["delivery"] == delivery and "team_id" not in detail
    assert thread == [message]
