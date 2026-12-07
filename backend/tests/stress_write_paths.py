"""The storage-fault matrix for message, note, membership, time and MCP writes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

import httpx
import pytest

from backend import mcp
from backend.routers.schema_api import breadcrumb_path
from backend.server import FIXTURES
from tests.stress_storage_faults import server

AGENT = "cc-testsess"
PROJECT = "alpha-labs"
PATHS = {"message": "messages.csv", "membership": "agent_memberships.csv", "time": "time_entries.csv",
         "entry": "decisions.csv", "note": "note_versions.csv"}


def rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream, strict=True))


def captured(root, cwd):
    chat = root / "projects" / PROJECT / "chats" / AGENT
    chat.mkdir()
    (chat / "meta.json").write_text(json.dumps({"agent_id": AGENT, "project": PROJECT, "tool": "claude-code"}))
    (chat / "chat.md").write_text("# Synthetic captured chat\n")
    crumb = breadcrumb_path(root, str(cwd))
    crumb.parent.mkdir(exist_ok=True)
    crumb.write_text(json.dumps({"agent_id": AGENT, "project": PROJECT, "session_id": "testsess-full",
                                 "cwd": str(cwd), "at": time.time()}))


def write(client, cwd, kind, *, initial=False, note_id=""):
    label = "old test value" if initial else "new test value"
    if kind in ("note", "entry"):
        translator = mcp.Translator(mcp.Api(str(client.base_url)), str(cwd))
        if kind == "note":
            tool, args = "note_write", {"text": "# " + label, "kind": "report"}
            if note_id:
                args.update(id=note_id, base=1)
        else:
            tool, args = "write_entry", {"lens": "decision", "fields": {"decision": label, "why": "fixture"}}
        reply = mcp.handle(translator, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": tool, "arguments": args}})
        result = reply["result"]
        answer = result["content"][0]["text"]
        return (False, answer) if result["isError"] else (True, json.loads(answer))
    if kind == "message":
        url, body = "/api/messages", {"to": AGENT, "text": label}
    elif kind == "time":
        url, body = "/api/time/start", {"project": PROJECT, "sprint_id": label, "note": label}
    else:
        url, body = f"/api/agents/{AGENT}/membership", {"op": "level", "value": 1 if initial else 3}
    response = client.post(url, json={**body, "actor": "operator"})
    return response.is_success, response.json() if response.is_success else f"{response.status_code}: {response.text}"


@contextmanager
def work_root(mode, tmp_path):
    if mode == "full":
        mount = Path("/sp-full")
        if not mount.is_mount():
            pytest.skip("needs dedicated 16 MiB tmpfs")
        assert any(line.split()[4] == str(mount) and " - tmpfs " in line
                   for line in Path("/proc/self/mountinfo").read_text().splitlines())
        assert shutil.disk_usage(mount).total <= 16 * 1024 * 1024 and not list(mount.iterdir())
    elif mode == "readonly":
        mount = Path("/sp-rw")
        ro = Path("/sp-ro")
        if not mount.is_mount() or not ro.is_mount():
            pytest.skip("needs scratch volume mounted twice")
        assert mount.samefile(ro) and os.statvfs(ro).f_flag & os.ST_RDONLY
    else:
        mount = tmp_path
    with tempfile.TemporaryDirectory(dir=mount) as folder:
        data = Path(folder) / "data"
        shutil.copytree(FIXTURES, data)
        root = tmp_path / "active"
        root.symlink_to(data)
        yield root, data


def leave_append_room(path):
    # Keep the ledger valid while leaving 16 writable bytes in its last allocated block.
    # A small append can otherwise succeed on an entirely full filesystem.
    records = rows(path)
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=[*records[0], "padding"], lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
    data = path.read_bytes()
    size = os.statvfs(path).f_frsize
    path.write_bytes(data[:-1] + b"x" * ((-len(data) - 16) % size) + b"\n")


@pytest.mark.parametrize("mode", ["full", "readonly", "kill"])
@pytest.mark.parametrize("kind", PATHS)
def test_write_path(kind, mode, tmp_path):
    with work_root(mode, tmp_path) as (root, data):
        captured(root, tmp_path)
        with server(root) as (client, _, _):
            ok, seed = write(client, tmp_path, kind, initial=True)
            assert ok, seed
        note_id = seed["id"] if kind == "note" else ""
        ledger = data / PATHS[kind]
        if mode == "full" and kind in ("membership", "time", "entry"):
            leave_append_room(ledger)
        before = ledger.read_bytes()
        previous = rows(ledger)
        version = Path(previous[-1]["file"]) if kind == "note" else None
        old_version = (data / version).read_bytes() if version else None
        # Stage note v2 in its own temporary file; readers still select v1.
        boundary = str(version.with_name("v002.md")) if version else ledger.name
        with server(root, target=boundary if mode == "kill" else "") as (client, proc, staged):
            if mode == "kill":
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(write, client, tmp_path, kind, note_id=note_id)
                    assert staged.wait(10), pending.result() if pending.done() else boundary
                    proc.kill()
                    proc.join(5)
                    assert proc.exitcode == -9
                    if kind in ("entry", "note"):
                        ok, error = pending.result(timeout=5)
                        assert not ok and "retry" in error.lower(), error
                    else:
                        with pytest.raises(httpx.RemoteProtocolError):
                            pending.result(timeout=5)
            else:
                filler = data.parent / "ballast"
                if mode == "full":
                    with filler.open("wb") as stream:
                        os.posix_fallocate(stream.fileno(), 0, shutil.disk_usage(data).free)
                else:
                    alias = tmp_path / "read-only"
                    alias.symlink_to(Path("/sp-ro") / data.relative_to("/sp-rw"))
                    alias.replace(root)
                ok, error = write(client, tmp_path, kind, note_id=note_id)
                assert not ok, error
                code, action = ("507", "free") if mode == "full" else ("503", "mount")
                assert code in error and action in error.lower(), error
                if mode == "full":
                    filler.unlink()
                else:
                    alias.symlink_to(data)
                    alias.replace(root)
        assert ledger.read_bytes() == before
        if version:
            assert (data / version).read_bytes() == old_version
        with server(root) as (client, _, _):
            ok, result = write(client, tmp_path, kind, note_id=note_id)
            assert ok, result
        after = rows(ledger)
        assert len(after) == len(previous) + 1
        assert after[:-1] == previous
        latest = after[-1]
        if kind == "membership":
            assert (latest["agent_id"], latest["op"], latest["value"]) == (AGENT, "level", "3")
        elif kind == "time":
            assert latest["note"] == latest["sprint_id"] == "new test value"
        elif kind == "entry":
            assert latest["decision_text"] == "new test value" and latest["agent_id"] == AGENT
        elif kind == "message":
            assert latest["text"] == "new test value" and latest["id"] == result["message"]["id"]
        if version:
            assert result["version"] == 2 and (data / after[-1]["file"]).read_text().startswith("# new test value")
            assert (data / version).read_bytes() == old_version
