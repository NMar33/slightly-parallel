"""The command log survives database loss, interrupted writes and restore."""
import csv
from datetime import datetime, timezone
from typing import cast, get_args

import pytest
from fastapi import HTTPException

from backend import backup, csvio, file_safety, messagedb, msgledger
from backend.agentops import contract as c
from backend.agentops.journal import COLUMNS, Fold, encode, journal
from backend.agentops.store import Store


def send(root):
    return msgledger.add(root, project="app", from_agent="Atlas", to_agent="Nova", text="wait")


BODY = {"request_id": "create", "name": "Vega"}


def seed(root):
    with Store.open(root, "Atlas", write=True) as s:
        def create():
            team = s.add(c.Team, "created", name="Vega", projects=["app"])
            s.edit(team, "renamed", name="Nova")
            s.add(c.Role, "catalog", name="Vega")
            s.add(c.ProjectSettings, "config", project="app", registry=True)
            launch = s.add(c.Launch, "spawn", project="app", team_id=team.id, initiator="Atlas",
                           request_id="launch")
            item = s.add(c.Item, "launch", launch_id=launch.id, name="Nova", key="Nova", parameters={},
                         coordinator_id="Atlas", mode="new", start="wait", stage="starting")
            s.add(c.Request, "queue", from_hub="Atlas", to_hub="Nova", author="Vega", work_id="work",
                  assignment_id="job", status="queued", revision=c.Result(result_id="result"),
                  rules=c.ConnectionType(id="review", purpose="review", sender_instruction="ask",
                                         receiver_instruction="check", trigger="manual", expected_result="report"))
            s.claim(lease(item))
            return team.id
        return s.once("ops_graph", BODY, create)


def lease(item):
    return c.Effect(id="lease", object_id=item.id, operation="spawn", status="claimed",
                    lease_owner="Atlas", lease_until=datetime(2030, 1, 1, tzinfo=timezone.utc))


def assert_recovered(root, key):
    journal.cache_clear()
    with Store.open(root, "Atlas", write=True) as s:
        assert s.once("ops_graph", BODY, lambda: pytest.fail("duplicate")) == key
        assert s.get(c.Team, key).name == "Nova"
        assert s.get(c.Team, key, 1).name == "Vega"
        assert s.cursor == 8
        assert s.events(6)[0].reason == "queue"
        assert s.needs_reconciliation(s.all(c.Request)[0])
        item = s.all(c.Item)[0]
        assert s.needs_reconciliation(item)
        assert not s.finish(lease(item), "done", None)
        with pytest.raises(HTTPException) as error:
            s.claim(lease(item))
        assert cast(dict, error.value.detail)["code"] == "reconciliation_required"
        with pytest.raises(HTTPException) as error:
            s.once("ops_graph", BODY | {"name": "Nova"}, lambda: pytest.fail("changed"))
        assert cast(dict, error.value.detail)["code"] == "request_conflict"


@pytest.mark.parametrize("damaged", [True, False])
def test_loss_of_runtime(tmp_path, damaged):
    key = seed(tmp_path)
    path = tmp_path / "agentops" / "agentops.sqlite"
    with Store.open(tmp_path, "Atlas") as s:
        assert not s.needs_reconciliation(s.all(c.Request)[0])
    if damaged:
        path.write_bytes(b"damaged")
    else:
        path.rename(tmp_path / "lost")
    assert_recovered(tmp_path, key)
    assert path.is_file()


def source_names(root):
    return {path.relative_to(root).as_posix() for path, _ in backup.walk_source(root)}


def test_windows_sources(monkeypatch):
    from pathlib import PureWindowsPath
    from backend.agentops import runtime

    class WindowsFile(PureWindowsPath):
        def is_file(self):
            return True

        def is_symlink(self):
            return False

    root = WindowsFile("Atlas")
    folder = root / "agentops"
    monkeypatch.setattr(runtime, "Path", PureWindowsPath)
    assert backup._excluded(PureWindowsPath(r"agentops\agentops.sqlite"))
    assert not backup._excluded(PureWindowsPath(r"agentops\commands.csv"))
    monkeypatch.setattr(backup, "_entries", lambda _: [folder / "commands.csv", folder / "agentops.sqlite"])
    assert list(backup.walk_source(root)) == [(folder / "commands.csv", "sp-data/agentops/commands.csv")]
    assert source_names(root) == {"agentops/commands.csv"}


def test_restore(tmp_path):
    root, archives = tmp_path / "data", tmp_path / "archives"
    root.mkdir()
    first = send(root)
    key = seed(root)
    sources = source_names(root)
    assert {"agentops/commands.csv", "agentops/roles.json", "agentops/settings.json"} <= sources
    assert "agentops/agentops.sqlite" not in sources
    snapshot = backup.create(root, archives, kind="manual")
    send(root)
    with Store.open(root, "Atlas", write=True) as s:
        s.edit(s.get(c.Team, key), "rename", name="Sirius")
    backup.restore(archives, snapshot.name, root)
    assert msgledger.read_all_rows(root) == [first]
    assert not (root / "agentops" / "agentops.sqlite").exists()
    assert_recovered(root, key)


def test_legacy_and_disabled(tmp_path):
    first = send(tmp_path)
    messagedb.initialize(tmp_path)
    with Store.open(tmp_path, "Atlas") as s:
        assert not s.all(c.Team)
    assert not (tmp_path / "agentops").exists()
    with messagedb.connection(tmp_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ao_*'").fetchall()
    assert msgledger.read_all_rows(tmp_path) == [first]


def test_torn_and_rollback(tmp_path):
    key = seed(tmp_path)
    path = tmp_path / "agentops" / "commands.csv"
    size = path.stat().st_size
    file_safety.write_append_receipt(path, size, b"Atlas,unfinished\n", store_payload=True)
    with path.open("ab") as f:
        f.write(b"Atlas,un")
    with pytest.raises(RuntimeError):
        with Store.open(tmp_path, "Atlas", write=True) as s:
            s.edit(s.get(c.Team, key), "changed", name="Sol")
            raise RuntimeError()
    assert path.stat().st_size == size
    with Store.open(tmp_path, "Atlas", write=True) as s:
        assert s.get(c.Team, key).name == "Nova"
        assert s.once("ops_graph", BODY, lambda: pytest.fail("duplicate")) == key


def test_oversized_change_cannot_poison_replay(tmp_path):
    key = seed(tmp_path)
    with pytest.raises(HTTPException) as error:
        with Store.open(tmp_path, "Atlas", write=True) as s:
            s.edit(s.get(c.Team, key), "rename", name="Vega" * csv.field_size_limit())
    assert error.value.status_code == 413
    journal.cache_clear()
    with Store.open(tmp_path, "Atlas") as s:
        assert s.get(c.Team, key).name == "Nova"


def test_effect_claim_and_result_are_unique(tmp_path):
    seed(tmp_path)
    with Store.open(tmp_path, "Atlas", write=True) as s:
        item = s.all(c.Item)[0]
        other = lease(item).model_copy(update={"id": "other"})
        with pytest.raises(HTTPException):
            s.claim(other)
        assert s.finish(lease(item), "done", "Nova")
        s.edit(item, "brief", stage="ready", delivery_status="pending")
    (tmp_path / "agentops" / "agentops.sqlite").rename(tmp_path / "lost")
    journal.cache_clear()
    with Store.open(tmp_path, "Atlas", write=True) as s:
        assert s.needs_reconciliation(s.all(c.Item)[0])
        assert s.get(c.Effect, "lease").result_id == "Nova"
        with pytest.raises(HTTPException):
            s.claim(other.model_copy(update={"operation": "brief"}))
        s.edit(s.all(c.Item)[0], "confirmed", delivery_status="delivered")
        with pytest.raises(HTTPException):
            s.claim(other)


def test_cached_command_cost(tmp_path, monkeypatch):
    counts = {"fold": 0, "read": 0, "append": 0}
    original_apply = Fold.apply
    original_append = csvio.append_checked

    def apply(state, cells):
        counts["fold"] += 1
        return original_apply(state, cells)

    def append(path, columns, row, check, **kwargs):
        def checked(rows):
            counts["read"] += len(rows)
            return check(rows)
        counts["append"] += 1
        return original_append(path, columns, row, checked, **kwargs)

    monkeypatch.setattr(Fold, "apply", apply)
    monkeypatch.setattr(csvio, "append_checked", append)
    path = tmp_path / "agentops" / "commands.csv"
    path.parent.mkdir()
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        for i in range(100):
            team = {"id": f"aot_{i:08x}", "name": "Vega", "version": 1, "projects": ["app"]}
            changes = [[f"aoe_{i:08x}", "Team", team, "created"]]
            writer.writerow(("Atlas", "2030-01-01T00:00:00+00:00", "ops_graph", str(i), "a" * 64,
                             encode(team["id"]), encode(changes), "created"))
    with Store.open(tmp_path, "Atlas") as store:
        assert store.cursor == 100
    assert counts == {"fold": 100, "read": 0, "append": 0}
    with Store.open(tmp_path, "Atlas", write=True) as s:
        assert s._state is store._state
        s.once("ops_graph", BODY, lambda: s.add(c.Team, "created", name="Nova", projects=["app"]).id)
    assert counts == {"fold": 101, "read": 100, "append": 1}


def test_duplicate_row_reports_location(tmp_path):
    seed(tmp_path)
    path = tmp_path / "agentops" / "commands.csv"
    row = path.read_bytes().splitlines(keepends=True)[1]
    with path.open("ab") as target:
        target.write(row)
    with pytest.raises(HTTPException) as error:
        with Store.open(tmp_path, "Atlas"):
            pytest.fail("invalid command accepted")
    assert "commands.csv line 3" in cast(dict, error.value.detail)["reason"]


def test_namespaced_ids_retry_collision(monkeypatch):
    assert len(set(c.PREFIXES.values())) == len(c.PREFIXES)
    for prefix in c.PREFIXES.values():
        assert prefix.startswith("ao") and prefix.endswith("_")
    suffixes = iter(["00000001", "00000002"])
    monkeypatch.setattr(msgledger.secrets, "token_hex", lambda n: next(suffixes))
    assert c.new_id(c.Team, {"aot_00000001"}) == "aot_00000002"


def test_existing_membership_levels():
    from backend.membership_fold import LEVELS
    for level in LEVELS:
        assert c.Membership(agent_id="Vega", project="app", level=level).level == level
    with pytest.raises(ValueError):
        c.Membership.model_validate(dict(agent_id="Vega", project="app", level="write"))
    with pytest.raises(ValueError):
        c.Membership(agent_id="Vega", project="app", level=99)


@pytest.mark.parametrize("operation", ["deliver", "brief", "stop_writer", "go", "handover", "branch",
                                       "worktree", "checkout", "session", "spawn", "prepare_wait", "future"])
def test_unsettled_intent_after_loss(tmp_path, operation):
    until = datetime(2030, 1, 1, tzinfo=timezone.utc)
    with Store.open(tmp_path, "Atlas", write=True) as store:
        attempt = store.add(c.Attempt, "reserve", request_id="request", executor="Sol", round=1,
                            revision=c.Result(result_id="result"), assigned_at=until, status="reserved")
        effect = c.Effect(id="first", object_id=attempt.id, operation=operation, status="claimed",
                          lease_owner="Atlas", lease_until=until)
        store.claim(effect)
    (tmp_path / "agentops" / "agentops.sqlite").rename(tmp_path / "lost")
    journal.cache_clear()
    with Store.open(tmp_path, "Atlas", write=True) as store:
        with pytest.raises(HTTPException) as error:
            store.claim(effect.model_copy(update={"id": "second"}))
        assert cast(dict, error.value.detail)["code"] == "reconciliation_required"
        assert store.needs_reconciliation(attempt)
        assert store.needs_reconciliation(store.get(c.Effect, effect.id))


def test_read_does_not_repair_or_create_files(tmp_path):
    seed(tmp_path)
    folder = tmp_path / "agentops"
    (folder / "agentops.sqlite").rename(tmp_path / "lost")
    (folder / "roles.json").write_text("{}")
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    with Store.open(tmp_path, "Atlas") as store:
        assert store.all(c.Role)[0].name == "Vega"
        assert store.needs_reconciliation(store.all(c.Request)[0])
    assert before == {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}


def test_lease_expiry(tmp_path, monkeypatch):
    from datetime import timedelta
    from backend import clocktime

    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clocktime, "now", lambda: now)
    effect = c.Effect(id="Atlas", object_id="Vega", operation="deliver", status="claimed",
                      lease_owner="Nova", lease_until=now + timedelta(seconds=1))
    with Store.open(tmp_path, "Nova", write=True) as store:
        store.claim(effect)
        assert not store.expire(store.get(c.Effect, effect.id))
    with Store.open(tmp_path, "Nova") as store:
        assert not store.needs_reconciliation(store.get(c.Effect, effect.id))
    now += timedelta(seconds=1)
    with Store.open(tmp_path, "Nova") as store:
        assert store.needs_reconciliation(store.get(c.Effect, effect.id))
    with Store.open(tmp_path, "Nova", write=True) as store:
        assert not store.finish(effect.model_copy(update={"id": "Astra"}), "done", "Sol")
        assert not store.finish(effect, "done", "Sol")
        assert store.needs_reconciliation(store.get(c.Effect, effect.id))
    with Store.open(tmp_path, "operator", write=True) as store:
        disputed = store.get(c.Effect, effect.id)
        assert store.resolve(disputed, "done", "Sol")
        assert not store.resolve(disputed, "cancelled", None)
        assert not store.finish(effect, "done", "Sirius")
        assert store.get(c.Effect, effect.id).result_id == "Sol"


def test_lost_lease_requires_verification(tmp_path):
    effect = c.Effect(id="Atlas", object_id="Vega", operation="branch", status="claimed",
                      lease_owner="Nova", lease_until=datetime(2090, 1, 1, tzinfo=timezone.utc))
    with Store.open(tmp_path, "Nova", write=True) as store:
        store.claim(effect)
    (tmp_path / "agentops" / "agentops.sqlite").rename(tmp_path / "lost")
    with Store.open(tmp_path, "operator", write=True) as store:
        intent = store.get(c.Effect, effect.id)
        assert not store.resolve(intent, "done", "Sol")
        assert store.expire(intent)
        assert not store.expire(intent)
        assert store.resolve(store.get(c.Effect, effect.id), "cancelled", None)
        assert not store.finish(effect, "done", "Sol")


def test_quarantine_retention(tmp_path, monkeypatch):
    from datetime import timedelta
    import logging
    from unittest.mock import Mock

    from backend import app_settings, clocktime
    from backend.agentops import runtime

    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clocktime, "now", lambda: now)
    log = Mock()
    monkeypatch.setattr(logging.getLogger(runtime.__name__), "info", log)
    folder = tmp_path / "agentops"
    folder.mkdir()
    db = folder / "agentops.sqlite"
    db.write_bytes(b"damaged")
    with runtime.runtime(folder, 0):
        pass
    damaged, = folder.glob("agentops.sqlite.damaged-*")
    targets = [damaged]
    for ext in ("-wal", "-shm", "-journal"):
        sidecar = folder / damaged.name.replace(".sqlite", ".sqlite" + ext)
        sidecar.touch()
        targets.append(sidecar)
    other = tmp_path / "projects" / "Atlas" / "agentops" / damaged.name
    other.parent.mkdir(parents=True)
    other.touch()
    protected = [folder / name for name in ("commands.csv", "roles.json", "agentops.sqlite.damaged-Nova",
                                             damaged.name + ".txt")]
    protected.extend(folder / name for name in (
        "agentops.sqlite-wal", "agentops.sqlite-shm", "agentops.sqlite-journal",
        "agentops.sqlite.damaged", "agentops.sqlite.damaged-x.bak",
        "agentops.sqlite.damaged-0000000000-" + "a" * 32,
        "agentops.sqlite.damaged-9999999999-" + "a" * 32,
        f"agentops.sqlite.damaged-{int(now.timestamp()) + 864000}-" + "b" * 32,
    ))
    for path in protected:
        path.touch()
    assert all(backup._excluded(p.relative_to(tmp_path)) for p in targets)
    assert not backup._excluded(other.relative_to(tmp_path))
    now += timedelta(days=90)
    runtime.maintain(tmp_path)
    assert all(p.exists() for p in targets)
    now += timedelta(seconds=1)
    app_settings.save(tmp_path, {"storage.agentops_damaged_days": 91})
    runtime.maintain(tmp_path)
    assert all(p.exists() for p in targets)
    now += timedelta(days=1)
    settings = tmp_path / "settings.json"
    saved = settings.read_bytes()
    settings.write_text("{")
    legacy = folder / ("agentops.sqlite.damaged-" + "a" * 32)
    legacy.touch()
    runtime.maintain(tmp_path)
    assert all(p.exists() for p in targets)
    settings.write_bytes(saved)
    runtime.maintain(tmp_path)
    assert (folder / (f"agentops.sqlite.damaged-{int(now.timestamp())}-" + "a" * 32)).exists()
    assert not any(p.exists() for p in targets)
    assert all(p.exists() for p in [*protected, other, db])
    assert {call.args[1] for call in log.call_args_list} == {p.name for p in targets}
    assert all(call.args[2] >= 91 for call in log.call_args_list)


def test_quarantine_skips_links(tmp_path, monkeypatch):
    from backend import clocktime
    from backend.agentops import runtime

    monkeypatch.setattr(clocktime, "now", lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
    folder = tmp_path / "agentops"
    folder.mkdir()
    target = tmp_path / "Vega"
    target.write_text("Atlas")
    link = folder / ("agentops.sqlite.damaged-1600000000-" + "a" * 32)
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symbolic links unavailable")
    runtime.maintain(tmp_path)
    assert link.is_symlink() and target.read_text() == "Atlas"


def test_owner_history(tmp_path, monkeypatch):
    from backend.agentops import access
    from backend.agentops.store import Store
    from tests.test_agentops_org import ATLAS, NOVA

    def history(store, record):
        monkeypatch.setattr(store, "events", lambda: pytest.fail("full journal traversal"))
        return store.owner_history(record)

    visible = {ATLAS, NOVA}
    monkeypatch.setattr(access, "member", lambda view, agent, project: agent in visible and project == "app")
    with Store.open(tmp_path, "operator", write=True) as store:
        item = store.add(c.Resource, "created", project="app", kind="environment", address="Sol",
                         purpose="Vega", owner=ATLAS, creator=ATLAS, status="active", created_at=c.timestamp())
        updated = store.edit(item, "extended", expires_at=None)
        moved = store.edit(updated, "transferred", owner=NOVA)
        assert history(store, moved) == []
    with Store.open(tmp_path, "operator") as store:
        live = history(store, moved)
        assert [(r["owner"], r["version"]) for r in live] == [(ATLAS, 1), (NOVA, 3)]
        assert history(store, item) == live[:1]
        assert [r["at"] for r in live] == [store._state.events[i][4] for i in (0, 2)]
    journal.cache_clear()
    with Store.open(tmp_path, "operator") as store:
        assert history(store, moved) == live
        visible.discard(ATLAS)
        assert history(store, moved) == [live[0] | {"owner": None}, live[1]]


def test_live_statuses():
    statuses = get_args(c.Resource.model_fields["status"].annotation)
    assert c.LIVE_STATUSES == {"active", "review"}
    assert c.LIVE_STATUSES <= set(statuses)
