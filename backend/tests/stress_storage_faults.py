"""Opt-in Linux container drill. See the test suite for its scratch mount layout."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
import errno
from multiprocessing import get_context
import os
from pathlib import Path
import shutil
import socket
import tempfile
import time

import httpx
import pytest

from backend.server import FIXTURES

TASK = "tk_bc_replica"
URL = f"/api/tasks/{TASK}"
PATCH = {"actor": "operator", "title": "Recovered task"}


def _serve(root, listener, target, staged, no_fsync):
    import uvicorn

    from backend import csvio, file_safety, msgledger
    from backend.server import create_app

    os.environ["SP_PORT"] = str(listener.getsockname()[1])
    app = create_app(data_root=root, watch=False, run_monitor=False, autoinstall_skills=False)
    replace = file_safety.replace_file
    if no_fsync:
        file_safety.DURABLE = False

    def pause():
        staged.set()
        time.sleep(60)  # parent kills only this spawned server

    def at_commit(src, dst):
        if target and Path(dst) == root / target:
            pause()
        replace(src, dst)

    file_safety.replace_file = at_commit
    msgledger._shared.replace_file = at_commit
    if target:
        def open_ledger(path, mode="r", **kwargs):
            stream = open(path, mode, **kwargs)
            if Path(path) == root / target and mode == "a":
                # The row is buffered in the writer; stop before its public flush.
                stream.flush = pause
            return stream
        csvio.open = open_ledger
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[listener])


@contextmanager
def server(root, *, target="", no_fsync=False):
    ctx = get_context("spawn")
    staged = ctx.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        proc = ctx.Process(target=_serve, args=(root, listener, target, staged, no_fsync))
        proc.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15) as client:
            deadline = time.monotonic() + 20
            while True:
                assert proc.is_alive() and time.monotonic() < deadline, "scratch SP did not start"
                try:
                    client.get("/api/health", headers={"Sec-Fetch-Site": "same-origin"}).raise_for_status()
                    break
                except httpx.ConnectError:
                    time.sleep(0.05)
            yield client, proc, staged
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join(5)
        proc.close()


def check_recovery(client, ledger, before):
    assert ledger.read_bytes() == before
    history = ledger.with_name("task_events.csv")
    assert history.read_bytes() == (FIXTURES / history.name).read_bytes()
    with ledger.open(newline="", encoding="utf-8") as stream:
        old = {row["id"]: row["title"] for row in csv.DictReader(stream, strict=True)}
    assert client.get(URL).json()["metadata"]["title"] == old[TASK]
    response = client.post(URL + "/update", json=PATCH)
    assert response.is_success, response.text
    assert client.get(URL).json()["metadata"]["title"] == PATCH["title"]
    with ledger.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream, strict=True))
        assert len(rows) == len(old)
        assert {row["id"]: row["title"] for row in rows} == {**old, TASK: PATCH["title"]}
    with history.open(newline="", encoding="utf-8") as stream:
        events = [row for row in csv.DictReader(stream, strict=True)
                  if row["task_id"] == TASK and row["field"] == "title" and row["new_value"] == PATCH["title"]]
    assert len(events) == 1 and events[0]["old_value"] == old[TASK]


@pytest.mark.parametrize("no_fsync", [False, True], ids=["fsync", "no-fsync-proxy"])
def test_server_killed_after_csv_flush_before_rename(tmp_path, no_fsync):
    root = tmp_path / "data"
    shutil.copytree(FIXTURES, root)
    ledger = root / "tasks.csv"
    with server(root, target="tasks.csv", no_fsync=no_fsync) as (client, proc, staged), ThreadPoolExecutor(max_workers=1) as pool:
        before = ledger.read_bytes()
        write = pool.submit(client.post, URL + "/update", json=PATCH)
        assert staged.wait(10), write.result() if write.done() else "write never reached rename"
        assert PATCH["title"].encode() in ledger.with_suffix(".csv.tmp").read_bytes()
        assert ledger.read_bytes() == before
        assert client.get(URL).json()["metadata"]["title"] != PATCH["title"]
        proc.kill()
        proc.join(5)
        assert proc.exitcode == -9
        with pytest.raises(httpx.RemoteProtocolError):
            write.result(timeout=5)
    with server(root) as (client, _, _):
        check_recovery(client, ledger, before)


def test_enospc_mid_task_rewrite():
    mount = Path("/sp-full")
    if not mount.is_mount():
        pytest.skip("needs the dedicated small /sp-full tmpfs")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    assert any(line.split()[4] == str(mount) and " - tmpfs " in line for line in mounts)
    assert shutil.disk_usage(mount).total <= 16 * 1024 * 1024 and not list(mount.iterdir())
    with tempfile.TemporaryDirectory(dir=mount) as tmp:
        root = Path(tmp) / "data"
        shutil.copytree(FIXTURES, root)
        ledger = root / "tasks.csv"
        # Preserve a pre-existing wide column. The replacement cannot fit in one block.
        with ledger.open(newline="", encoding="utf-8") as stream:
            records = list(csv.reader(stream))
        with ledger.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow([*records[0], "legacy"])
            for row in records[1:]:
                writer.writerow([*row, "x" * 8192])
        with server(root) as (client, _, _):
            before = ledger.read_bytes()
            block = os.statvfs(mount).f_frsize
            with (Path(tmp) / "ballast").open("wb") as filler:
                os.posix_fallocate(filler.fileno(), 0, shutil.disk_usage(mount).free - block)
                response = client.post(URL + "/update", json=PATCH)
                assert response.status_code == 507, response.text
                detail = response.json()["detail"].lower()
                assert "full" in detail and "nothing was written" in detail and "free" in detail
                assert not ledger.with_suffix(".csv.tmp").exists()
            Path(filler.name).unlink()
            check_recovery(client, ledger, before)


def test_read_only_mount_then_writable_again(tmp_path):
    rw, ro = Path("/sp-rw"), Path("/sp-ro")
    if not rw.is_mount() or not ro.is_mount():
        pytest.skip("needs writable and read-only mounts of the same scratch volume")
    assert rw.samefile(ro) and os.statvfs(ro).f_flag & os.ST_RDONLY
    with tempfile.TemporaryDirectory(dir=rw) as tmp:
        data = Path(tmp) / "data"
        shutil.copytree(FIXTURES, data)
        root = tmp_path / "active-root"
        root.symlink_to(data)
        ledger = data / "tasks.csv"
        with server(root) as (client, _, _):
            before = ledger.read_bytes()
            # The running server keeps its configured path throughout the remount simulation.
            def point_at(target):
                link = tmp_path / "next-root"
                link.symlink_to(target)
                link.replace(root)

            point_at(ro / data.relative_to(rw))
            with pytest.raises(OSError) as exc:
                (root / "mount-probe").touch()
            assert exc.value.errno == errno.EROFS
            response = client.post(URL + "/update", json=PATCH)
            assert response.status_code == 503, response.text
            detail = response.json()["detail"].lower()
            assert "read-only" in detail and "nothing was written" in detail and "mount" in detail
            assert client.get(URL).status_code == 200
            point_at(data)
            check_recovery(client, ledger, before)
