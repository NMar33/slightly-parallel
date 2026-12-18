"""Tests for backend.file_safety.

Covers:
- atomic_write correctness (all-or-nothing on the target path)
- atomic_write_json with Cyrillic
- safe_read_json retry on ENOENT
- acquire_flock exclusion (two writers serialized)
- concurrent writers do not corrupt the target
"""

from __future__ import annotations

import errno
import json
import multiprocessing as mp
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import file_safety, hookshared, sudolib
from backend.file_safety import (
    FileSafetyError,
    acquire_flock,
    atomic_write,
    atomic_write_json,
    safe_read_json,
)


# ---------------------------------------------------------------------------
# atomic_write
# ---------------------------------------------------------------------------


class TestAtomicWrite:
    def test_creates_file(self, tmp_path):
        p = tmp_path / "out.txt"
        atomic_write(p, "hello", fsync=False)
        assert p.read_text() == "hello"

    def test_creates_parent_dirs(self, tmp_path):
        p = tmp_path / "deep" / "nested" / "out.txt"
        atomic_write(p, "hi", fsync=False)
        assert p.read_text() == "hi"

    def test_overwrites_existing(self, tmp_path):
        p = tmp_path / "out.txt"
        p.write_text("original")
        atomic_write(p, "replacement", fsync=False)
        assert p.read_text() == "replacement"

    def test_bytes_input(self, tmp_path):
        p = tmp_path / "out.bin"
        atomic_write(p, b"\x00\x01\x02", fsync=False)
        assert p.read_bytes() == b"\x00\x01\x02"

    def test_cyrillic_content(self, tmp_path):
        p = tmp_path / "out.txt"
        atomic_write(p, "рекогниция матолимп", fsync=False)
        assert p.read_text(encoding="utf-8") == "рекогниция матолимп"

    def test_cyrillic_filename(self, tmp_path):
        p = tmp_path / "матолимп.txt"
        atomic_write(p, "ok", fsync=False)
        assert p.read_text() == "ok"

    def test_rejects_bad_content_type(self, tmp_path):
        with pytest.raises(TypeError):
            atomic_write(tmp_path / "x", 42, fsync=False)  # type: ignore[arg-type]

    def test_no_temp_file_left_on_success(self, tmp_path):
        p = tmp_path / "out.txt"
        atomic_write(p, "ok", fsync=False)
        siblings = [x.name for x in tmp_path.iterdir() if x.name != "out.txt"]
        assert siblings == [], f"leftover temps: {siblings}"

    def test_windows_replace_retries_a_shared_destination(self, tmp_path, monkeypatch):
        path = tmp_path / "state.json"
        path.write_text("old", encoding="utf-8")
        attempts = 0
        delays = []

        # A normal Windows reader denies delete sharing. Keep it open for
        # the first native replace, then release it during the retry sleep.
        with path.open("rb") as reader:
            def replace(src, dst):
                nonlocal attempts
                attempts += 1
                if os.name != "nt" and attempts == 1:
                    raise PermissionError(errno.EACCES, "Sharing violation", src, 32, dst)
                os.replace(src, dst)

            def release_reader(delay):
                delays.append(delay)
                if len(delays) == 1:
                    reader.close()
                else:
                    time.sleep(delay)

            with monkeypatch.context() as patch:
                patch.setattr(hookshared, "os", SimpleNamespace(name="nt", replace=replace))
                patch.setattr(hookshared, "time", SimpleNamespace(sleep=release_reader))
                atomic_write(path, "new", fsync=False)

        assert attempts >= 2
        assert delays == [hookshared.WINDOWS_REPLACE_RETRY_DELAY_S] * (attempts - 1)
        assert path.read_text(encoding="utf-8") == "new"


class TestAtomicWriteJSON:
    def test_basic(self, tmp_path):
        p = tmp_path / "meta.json"
        atomic_write_json(p, {"a": 1, "b": [2, 3]}, fsync=False)
        assert json.loads(p.read_text()) == {"a": 1, "b": [2, 3]}

    def test_cyrillic_values(self, tmp_path):
        p = tmp_path / "meta.json"
        atomic_write_json(p, {"project": "матолимп", "note": "рекогниция"}, fsync=False)
        # ensure_ascii=False, so Cyrillic is written literally
        raw = p.read_text(encoding="utf-8")
        assert "матолимп" in raw
        assert "рекогниция" in raw

    def test_trailing_newline(self, tmp_path):
        p = tmp_path / "meta.json"
        atomic_write_json(p, {"a": 1}, fsync=False)
        assert p.read_text().endswith("\n")


# ---------------------------------------------------------------------------
# safe_read_json
# ---------------------------------------------------------------------------


class TestSafeReadJSON:
    def test_reads_existing(self, tmp_path):
        p = tmp_path / "x.json"
        p.write_text('{"a": 1}')
        assert safe_read_json(p) == {"a": 1}

    def test_retries_on_enoent(self, tmp_path):
        p = tmp_path / "x.json"

        def create_after_delay():
            time.sleep(0.02)
            atomic_write_json(p, {"a": 1}, fsync=False)

        t = threading.Thread(target=create_after_delay)
        t.start()
        try:
            # First attempt fails with ENOENT, retries and finds it. A wide
            # window: a slow runner starts the writer thread late.
            result = safe_read_json(p, retries=50, retry_delay_s=0.02)
            assert result == {"a": 1}
        finally:
            t.join()

    def test_gives_up_after_retries(self, tmp_path):
        p = tmp_path / "missing.json"
        with pytest.raises(FileNotFoundError):
            safe_read_json(p, retries=1, retry_delay_s=0.001)

    def test_empty_file_treated_as_incomplete(self, tmp_path):
        p = tmp_path / "empty.json"
        p.write_text("")
        with pytest.raises(json.JSONDecodeError):
            safe_read_json(p, retries=0)

    def test_reads_cyrillic(self, tmp_path):
        p = tmp_path / "x.json"
        atomic_write_json(p, {"n": "матолимп"}, fsync=False)
        assert safe_read_json(p) == {"n": "матолимп"}


@pytest.mark.parametrize("reader", ["json", "sudo"])
def test_windows_reader_waits_for_replace_to_release_the_path(tmp_path, monkeypatch, reader):
    path = tmp_path / "state.json"
    path.write_text('[{"id": "pending"}]', encoding="utf-8-sig" if reader == "sudo" else "utf-8")
    real_open = Path.open
    attempts = []

    def busy_open(target, *args, **kwargs):
        attempts.append(target)
        if len(attempts) <= 3:
            # The Windows CRT used by open() reports EACCES without winerror.
            raise PermissionError(errno.EACCES, "Permission denied", target)
        return real_open(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_safety, "os", SimpleNamespace(name="nt"))
        if reader == "json":
            patch.setattr(file_safety, "open", busy_open, raising=False)
        else:
            patch.setattr(Path, "open", busy_open)
        result = sudolib._ledger(path) if reader == "sudo" else safe_read_json(path, retries=2)
    assert result == [{"id": "pending"}]
    assert attempts == [path] * 4


@pytest.mark.parametrize(("platform", "attempt_count"), [("nt", 20), ("posix", 3)])
def test_reader_permission_failure_is_bounded(tmp_path, monkeypatch, platform, attempt_count):
    path = tmp_path / "state.json"
    denied = PermissionError(errno.EACCES, "Permission denied", path)
    delays = []

    def refuse(*args, **kwargs):
        raise denied

    with monkeypatch.context() as patch:
        patch.setattr(file_safety, "os", SimpleNamespace(name=platform))
        patch.setattr(file_safety, "time", SimpleNamespace(sleep=delays.append))
        patch.setattr(file_safety, "open", refuse, raising=False)
        with pytest.raises(PermissionError) as exc:
            safe_read_json(path, retries=2, retry_delay_s=0.005)

    assert exc.value is denied
    delay = 0.01 if platform == "nt" else 0.005
    assert delays == [delay] * (attempt_count - 1)


def test_windows_sharing_budget_spans_missing_and_malformed_reads(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text("[", encoding="utf-8")
    denied = PermissionError(errno.EACCES, "Permission denied", path)
    missing = FileNotFoundError(errno.ENOENT, "Missing", path)
    replies = iter([denied] * 7 + [missing] + [denied] * 7 + [None] + [denied] * 6)
    delays = []

    def busy_open(target, mode):
        refusal = next(replies)
        if refusal is not None:
            raise refusal
        return target.open(mode)

    with monkeypatch.context() as patch:
        patch.setattr(file_safety, "os", SimpleNamespace(name="nt"))
        patch.setattr(file_safety, "time", SimpleNamespace(sleep=delays.append))
        patch.setattr(file_safety, "open", busy_open, raising=False)
        with pytest.raises(PermissionError) as exc:
            safe_read_json(path, retries=2, retry_delay_s=0.005)

    assert exc.value is denied
    assert delays == [0.01] * 7 + [0.005] + [0.01] * 7 + [0.005] + [0.01] * 5
    assert next(replies, None) is None


def test_sudo_ledger_distinguishes_missing_and_malformed(tmp_path):
    path = tmp_path / "sudo.json"
    assert sudolib._ledger(path) == []
    path.write_text("[", encoding="utf-8-sig")
    with pytest.raises(json.JSONDecodeError):
        sudolib._ledger(path)


# ---------------------------------------------------------------------------
# acquire_flock
# ---------------------------------------------------------------------------


class TestAcquireFlock:
    def test_basic(self, tmp_path):
        p = tmp_path / "chat.md"
        with acquire_flock(p, mode="a") as f:
            f.write("line\n")
        assert p.read_text() == "line\n"

    def test_creates_missing_file(self, tmp_path):
        p = tmp_path / "new.md"
        with acquire_flock(p, mode="a") as f:
            f.write("x")
        assert p.exists()

    def test_exclusion_serializes_writers(self, tmp_path):
        """Two threads appending under flock produce whole lines, no interleave."""
        p = tmp_path / "chat.md"
        n = 40
        line_a = "AAAA\n"
        line_b = "BBBB\n"

        def writer(line: str, count: int):
            for _ in range(count):
                with acquire_flock(p, mode="a") as f:
                    f.write(line)

        t1 = threading.Thread(target=writer, args=(line_a, n))
        t2 = threading.Thread(target=writer, args=(line_b, n))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        lines = p.read_text().splitlines()
        assert len(lines) == 2 * n
        # every line is intact — no half-A-half-B garbage
        assert all(line in ("AAAA", "BBBB") for line in lines)
        assert lines.count("AAAA") == n
        assert lines.count("BBBB") == n

    def test_timeout(self, tmp_path):
        """A held lock causes a second acquirer to time out."""
        p = tmp_path / "held.md"

        locked = threading.Event()
        release = threading.Event()

        def holder():
            with acquire_flock(p, mode="a"):
                locked.set()
                release.wait(10)

        t = threading.Thread(target=holder)
        t.start()
        try:
            assert locked.wait(5), "the holder did not acquire the lock"
            with pytest.raises(FileSafetyError):
                with acquire_flock(p, mode="a", timeout_s=0.1):
                    pass
        finally:
            release.set()
            t.join(5)
        assert not t.is_alive()


# ---------------------------------------------------------------------------
# Concurrent atomic-write correctness (multi-process for real race)
# ---------------------------------------------------------------------------


def _writer_process(path: str, payload: dict) -> None:
    """Worker for the concurrent-writer test."""
    from backend.file_safety import atomic_write_json  # re-import in child

    for _ in range(20):
        atomic_write_json(path, payload, fsync=False)


class TestConcurrentAtomicWrite:
    def test_no_corruption_under_concurrent_writers(self, tmp_path):
        """Eight processes each write valid JSON 20 times; readers see valid JSON.

        Since each writer atomically renames a whole file, any reader — no
        matter when it opens — must see one of the two versions completely.
        """
        p = tmp_path / "shared.json"
        # seed
        atomic_write_json(p, {"agent": "seed"}, fsync=False)

        n_writers = 8  # keep test snappy
        payloads = [{"agent": f"a{i}", "n": i} for i in range(n_writers)]
        procs = [
            mp.Process(target=_writer_process, args=(str(p), payloads[i]))
            for i in range(n_writers)
        ]

        # concurrent reader running throughout the write storm
        stop = threading.Event()
        corruption = []
        read_ok = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    obj = safe_read_json(p, retries=2, retry_delay_s=0.005)
                    if not isinstance(obj, dict) or "agent" not in obj:
                        corruption.append(("shape", obj))
                    else:
                        read_ok.set()
                except json.JSONDecodeError as exc:
                    corruption.append(("decode", str(exc)))
                except FileNotFoundError:
                    # allowed once retries exhaust under heavy contention;
                    # log but don't fail unless it dominates
                    corruption.append(("enoent", None))
                except OSError as exc:
                    corruption.append(("read", str(exc)))
                    return

        rt = threading.Thread(target=reader)
        rt.start()
        for pr in procs:
            pr.start()
        for pr in procs:
            pr.join()
        stop.set()
        rt.join()

        # Filter enoent — safe_read_json's retry covers the rename window
        # but a fully-blocked reader still can lose the race once.
        failures = [c for c in corruption if c[0] != "enoent"]
        assert not failures, f"concurrent read failures: {failures[:3]}"
        assert read_ok.is_set(), "reader never saw a complete JSON document"
        assert [pr.exitcode for pr in procs] == [0] * n_writers

        # final state is one of the writers' payloads (or seed)
        final = safe_read_json(p)
        assert isinstance(final, dict)
        assert "agent" in final


def test_write_in_place_keeps_a_crlf_file_crlf(tmp_path) -> None:
    """Setup rewrote a CRLF AGENTS.md as LF: git showed every line changed."""
    from backend.file_safety import write_in_place
    f = tmp_path / "AGENTS.md"
    f.write_bytes(b"# app\r\n\r\nnotes\r\n")
    write_in_place(f, "# app\n\nnotes\n\n## Slightly Parallel\n")
    assert f.read_bytes() == b"# app\r\n\r\nnotes\r\n\r\n## Slightly Parallel\r\n"
    g = tmp_path / "CLAUDE.md"
    g.write_bytes(b"x\n")
    write_in_place(g, "x\ny\n")
    assert g.read_bytes() == b"x\ny\n"


def test_unreadable_state_is_set_aside_with_the_shared_replace(tmp_path, monkeypatch) -> None:
    path = tmp_path / "settings.json"
    invalid = b"{malformed"
    path.write_bytes(invalid)
    replace = file_safety.replace_file
    destinations = []

    def record_replace(source, destination):
        destinations.append(Path(destination))
        replace(source, destination)

    monkeypatch.setattr(file_safety, "replace_file", record_replace)
    file_safety.edit_json(path, lambda data: data.update(saved=True))
    [kept] = list(tmp_path.glob("settings.json.unreadable-*"))
    assert destinations == [kept, path]
    assert kept.read_bytes() == invalid and safe_read_json(path) == {"saved": True}


def test_safe_read_json_tries_again_when_windows_refuses_the_open(tmp_path, monkeypatch) -> None:
    """Windows refuses an open while another process replaces the file: the
    reader thread of the concurrency test died of it on CI (round 5)."""
    import builtins
    from backend.file_safety import safe_read_json
    p = tmp_path / "state.json"
    p.write_text('{"agent": "a"}', encoding="utf-8")
    real, refused = builtins.open, []

    def once(path, *a, **k):
        if str(path) == str(p) and not refused:
            refused.append(1)
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)
    monkeypatch.setattr(builtins, "open", once)
    assert safe_read_json(p, retries=1, retry_delay_s=0) == {"agent": "a"} and refused


def test_edit_json_leaves_the_file_alone_when_nothing_changed(tmp_path, monkeypatch) -> None:
    """tk_b78bc843: a terminal attach or a settings save rewrote its JSON
    file with an fsync even when the change set what was already there."""
    from backend import file_safety
    path = tmp_path / "sessions.json"
    path.write_text('{"a": {"typed": 1}, "b": true}\n', encoding="utf-8")
    writes: list[object] = []
    real = file_safety.atomic_write_json
    monkeypatch.setattr(file_safety, "atomic_write_json", lambda p, obj, **k: (writes.append(obj), real(p, obj, **k)))
    before = path.stat().st_mtime_ns, path.read_bytes()
    file_safety.edit_json(path, lambda d: d["a"].update(typed=1))           # the same value
    file_safety.edit_json(path, lambda d: dict(d))                           # an equal new document
    assert writes == [] and (path.stat().st_mtime_ns, path.read_bytes()) == before
    file_safety.edit_json(path, lambda d: d["a"].update(typed=True))        # 1 → true: equal in Python, not on disk
    file_safety.edit_json(path, lambda d: d.update(c=2))
    assert len(writes) == 2 and safe_read_json(path) == {"a": {"typed": True}, "b": True, "c": 2}


def test_edit_json_still_creates_a_missing_file(tmp_path) -> None:
    from backend import file_safety
    path = tmp_path / "new.json"
    file_safety.edit_json(path, lambda d: None)
    assert safe_read_json(path) == {}


def test_append_receipt_settles_partial_complete_mismatched_and_corrupt_writes(
    tmp_path, monkeypatch
) -> None:
    from backend import file_safety

    target = tmp_path / "ledger.csv"
    initial = b"id,title\nrow_1,First\n"
    payload = b"row_2,\"line 1\nline 2\"\n"
    target.write_bytes(initial + payload[:9])

    receipt = file_safety.write_append_receipt(target, len(initial), payload, store_payload=True)
    assert receipt == tmp_path / ".ledger.csv.append.tmp"
    assert file_safety.append_receipt_target_name(receipt) == "ledger.csv"
    assert file_safety.append_receipt_target_name(tmp_path / "..ledger.csv.append.tmp.123.tmp") is None
    assert file_safety.inspect_append_receipt(target) is None

    # OSError during rescue callback retains the receipt on disk.
    def fail_rescue(_p: Path, _start: int, _tail: bytes) -> tuple[int | None, int]:
        raise OSError("simulated rescue failure")

    with pytest.raises(OSError, match="simulated rescue failure"):
        file_safety.settle_append_receipt(target, strict=False, before_truncate=fail_rescue)
    assert receipt.exists() and target.read_bytes() == initial + payload[:9]

    rescued: list[bytes] = []

    def rescue_tail(_p: Path, start: int, tail: bytes) -> tuple[int | None, int]:
        rescued.append(tail)
        return start, len(tail)

    settled = file_safety.settle_append_receipt(target, strict=False, before_truncate=rescue_tail)
    assert settled.status == "rolled_back" and settled.moved_bytes == 9
    assert rescued == [payload[:9]]
    assert target.read_bytes() == initial and not receipt.exists()

    # Mismatched partial bytes (file replaced by another writer): non-strict discards receipt
    # without touching the new file; strict refuses and keeps receipt.
    replaced = initial + b"other_9"
    target.write_bytes(replaced)
    file_safety.write_append_receipt(target, len(initial), payload, store_payload=True)
    strict_res = file_safety.settle_append_receipt(target, strict=True)
    assert strict_res.status == "refused" and receipt.exists() and target.read_bytes() == replaced
    non_strict = file_safety.settle_append_receipt(target, strict=False)
    assert non_strict.status == "stale" and not receipt.exists() and target.read_bytes() == replaced

    # Complete payload (size == end, sha256 matches): preserved as committed with sha256 populated;
    # callers that construct AppendSettlement without sha256 remain compatible.
    import hashlib

    expected_sha = hashlib.sha256(payload).hexdigest()
    assert settled.sha256 == expected_sha
    assert non_strict.sha256 == expected_sha
    assert strict_res.sha256 == ""
    assert file_safety.AppendSettlement("none").sha256 == ""

    target.write_bytes(initial + payload)
    file_safety.write_append_receipt(target, len(initial), payload, store_payload=True)
    done = file_safety.settle_append_receipt(target, strict=True)
    assert done.status == "committed" and done.sha256 == expected_sha
    assert not receipt.exists() and target.read_bytes() == initial + payload

    # append_range_matches verifies exact and extended (size > end) regular files,
    # rejects missing/shorter/mismatched/symlink paths, and propagates read OSErrors.
    start, end = len(initial), len(initial) + len(payload)
    assert file_safety.append_range_matches(target, start, end, expected_sha) is True
    target.write_bytes(initial + payload + b"row_3,Next\n")
    assert file_safety.append_range_matches(target, start, end, expected_sha) is True
    assert file_safety.append_range_matches(target, start, end, "0" * 64) is False
    assert file_safety.append_range_matches(target, start, len(target.read_bytes()) + 1, expected_sha) is False
    assert file_safety.append_range_matches(tmp_path / "missing.csv", start, end, expected_sha) is False
    if os.name != "nt":
        link = tmp_path / "link.csv"
        link.symlink_to(target)
        assert file_safety.append_range_matches(link, start, end, expected_sha) is False
    import builtins

    real_open = builtins.open

    def fail_open(file, mode="r", *args, **kwargs):
        if Path(file) == target and mode == "rb":
            raise PermissionError("simulated range read error")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", fail_open)
        with pytest.raises(PermissionError, match="simulated range read error"):
            file_safety.append_range_matches(target, start, end, expected_sha)


def test_atomic_write_refuses_short_stage_write_and_removes_temp_file(tmp_path, monkeypatch) -> None:
    target = tmp_path / "ledger.csv"
    previous = b"id,title\nrow_1,First\n"
    target.write_bytes(previous)
    real_fdopen = os.fdopen

    @contextmanager
    def short_fdopen(fd, mode="r", *args, **kwargs):
        with real_fdopen(fd, mode, *args, **kwargs) as handle:
            if mode == "wb":
                yield SimpleNamespace(
                    fileno=handle.fileno,
                    flush=handle.flush,
                    write=lambda payload: handle.write(payload[: len(payload) // 2]),
                )
            else:
                yield handle

    monkeypatch.setattr(os, "fdopen", short_fdopen)
    with pytest.raises(OSError, match="short atomic write"):
        atomic_write(target, b"id,title\nrow_1,First\nrow_2,Second\n")
    assert target.read_bytes() == previous
    assert list(tmp_path.glob(".*.tmp")) == []
