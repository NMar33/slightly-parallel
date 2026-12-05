"""An append failure preserves every byte of a ledger, including its old schema."""
import errno

import pytest

from backend import csvio


@pytest.mark.parametrize("widen", [False, True])
def test_partial_append_can_be_retried(tmp_path, monkeypatch, widen):
    path = tmp_path / "ledger.csv"
    original = b"id,title\r\nold,Existing\r\n"
    path.write_bytes(original)
    columns = ["id", "title", "extra"] if widen else ["id", "title"]
    row = {"id": "new", "title": "New record", "extra": "value"}

    def short_write(target, mode="r", **options):
        stream = open(target, mode, **options)
        if mode in ("a", "w"):
            write = stream.write

            def fail_on_new_record(text):
                if "new,New record" in text:
                    write(text[:text.index("new,New record") + 5])
                    raise OSError(errno.ENOSPC, "short CSV write")
                return write(text)

            stream.write = fail_on_new_record
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(csvio, "open", short_write, raising=False)
        with pytest.raises(OSError):
            csvio.append_row(path, columns, row)
    assert path.read_bytes() == original
    csvio.append_row(path, columns, row)
    assert csvio.read_rows(path) == [
        {key: {"id": "old", "title": "Existing"}.get(key, "") for key in columns},
        {key: row[key] for key in columns},
    ]


def test_failed_callback_restores_old_schema(tmp_path):
    path = tmp_path / "ledger.csv"
    original = b"id,title\r\nold,Existing"
    path.write_bytes(original)

    def reject():
        raise OSError(errno.ENOSPC, "cannot save detail")

    with pytest.raises(OSError):
        csvio.append_if_absent(path, ["id", "title", "extra"], {"id": "new"}, after_append=reject)
    assert path.read_bytes() == original
