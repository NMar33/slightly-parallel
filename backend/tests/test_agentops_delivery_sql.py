"""An ordinary record and hook claim keep the same SQL across the v1 upgrade."""
from backend import messagedb, msgledger
from tests.test_agentops_delivery_modes import ATLAS, NOVA, legacy_database


def test_normal_statements(tmp_path, monkeypatch):
    connect = messagedb.sqlite3.connect
    statements = []

    def trace(sql):
        statements.append(" ".join(sql.split()))

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace)
        return db

    def capture(root):
        statements.clear()
        message, _ = msgledger.record(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Sol")
        recorded = statements.copy()
        statements.clear()
        assert [row["id"] for row in msgledger.claim_for_hook(root, NOVA)] == [message["id"]]
        assert recorded and statements
        return recorded, statements.copy()

    before, after = tmp_path / "Atlas", tmp_path / "Nova"
    legacy_database(before, monkeypatch)
    legacy_database(after, monkeypatch)
    messagedb.initialize(after)
    # Keep bound values identical without masking SQL literals in the trace.
    monkeypatch.setattr(msgledger, "new_id", lambda _: "msg_00000001")
    monkeypatch.setattr(msgledger, "now_local", lambda: "2030-01-01T00:00:00")
    monkeypatch.setattr(messagedb.sqlite3, "connect", traced)
    assert capture(before) == capture(after)
