"""Keep the existing HEAD lookup tolerant when sharing its packed ref parser."""
import io

import pytest

from backend import gitmirror, gitwork


def test_fast_head(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "Atlas"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Sol\n")
    oid = "A" * 40
    lines = ["# pack-refs", "^" + oid, "", "bad refs/heads/Sol", f" {oid} refs/heads/Sol ", "b" * 40 + " refs/heads/Sol"]
    (git / "packed-refs").write_text("\n".join(lines))
    parser = gitwork.packed_refs
    calls = []

    def observe(lines, *, strict=False):
        calls.append(strict)
        return parser(lines, strict=strict)

    monkeypatch.setattr(gitwork, "packed_refs", observe)
    assert gitwork._fast_head(root) == oid.lower()
    assert calls == [False]
    with pytest.raises(ValueError):
        list(parser(lines, strict=True))
    assert list(parser(lines[:3] + lines[-1:], strict=True)) == [("refs/heads/Sol", "b" * 40)]


def test_limit(tmp_path):
    head = tmp_path / "HEAD"
    data = b"a" * gitmirror.MAX_REF_BYTES
    head.write_bytes(data)
    assert gitmirror.read_ref_bytes(head) == data
    head.write_bytes(data + b"a")
    assert gitmirror.read_ref_bytes(head) is None
    assert gitmirror.read_ref_bytes(head, opener=lambda _: io.BytesIO(b"Sol"), limit=3) == b"Sol"
    assert gitmirror.read_ref_bytes(head, opener=lambda _: io.BytesIO(b"Sol"), limit=2) is None
