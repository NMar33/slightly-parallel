import os
import stat
from pathlib import Path
from types import SimpleNamespace

from backend import writekeys


def test_old_receipts_and_sidecars_expire_without_removing_recent_or_interrupted_requests(tmp_path):
    old = writekeys.digest("old")
    recent = writekeys.digest("recent")
    root = tmp_path / "write_requests"
    for key in (old, recent):
        writekeys.reserve(tmp_path, "note", key, "payload", "target")
    receipt = root / "note" / (old + ".json")
    old_lock = receipt.with_suffix(".intent.lock")
    old_lock.touch()
    interrupted = root / "now-create" / (old + ".json")
    interrupted.parent.mkdir()
    interrupted.write_text("{}")
    for file in (receipt, old_lock, interrupted):
        os.utime(file, (1, 1))
    writekeys.prune(tmp_path, cutoff=2)
    assert not receipt.exists()
    assert not old_lock.exists()
    assert writekeys.reservation(tmp_path, "note", recent, "payload") == {"payload": "payload", "target": "target"}
    assert interrupted.exists()


def test_receipt_cleanup_skips_a_directory_with_the_windows_reparse_flag(tmp_path, monkeypatch):
    resource = tmp_path / "write_requests" / "note"
    resource.mkdir(parents=True)
    receipt = resource / (writekeys.digest("old") + ".json")
    receipt.write_text("{}")
    os.utime(receipt, (1, 1))
    lstat = Path.lstat

    def attributes(path):
        result = lstat(path)
        if path == resource:
            return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return result

    monkeypatch.setattr(Path, "lstat", attributes)
    writekeys.prune(tmp_path, cutoff=2)
    assert receipt.exists()
