"""The operator's answers, ticks and comments across a note's versions (tk_0e955550).

A mark names its item by the item's text (``nt_…:q:<hash of question and
options>``, ``nt_…:k:<hash of the line>``), so a new version that only
renumbers a question used to leave the answer behind: the page and
``notes {id}`` showed the question unanswered, the answer only in
``note_marks.csv``.

Here a mark follows its item from the version it was made on to the
current one, one version step at a time, always — even when its id is in
the current text: an id proves nothing (two questions alike in North and
South swap ids when the sections swap). An item of one version is an item
of the next only when the next has exactly one item that is the same:

the same section, the same text and (a question) the same options — all as
written, only their spaces trimmed at the edges and collapsed inside: no
number, letter, case, mark or markup is set aside («1. Gate» and «2. Gate»,
«**Yes**» and «Yes» are other texts) — and the earlier version, too, has
only that one. The one allowance: the order of the options is free (the
same set of options; the answer moves with its option's text). A renamed
section, a renumbered question, or an item moved to another section is not
the same item: its answer stays on the earlier version. Nothing is carried
by closeness either.

Anything else is not guessed: the act is listed under ``earlier`` with the
question (or line) and the version it was last in, and the page shows it as
an answer to that earlier version. Copies do not move: what was copied is
the old text.

One path places every act (place()): the page's marks (settle), an earlier
version read as it was, the comments (settle_comments) and note_write's
refusal (notelib._unread_acts) ask it the same question — where the act made
on version i stands in version N — and an answer travels as its option's
text; an index is worked out only to show it in a given version.

Nothing is written: the steps are worked out from the version files, which
never change, so a cache keyed by their paths stays right, and answers lost
before this existed are found the same way.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

def norm(s: str) -> str:
    """A section, question or line as compared: as written, its spaces
    trimmed at the edges and collapsed inside — nothing else. No number,
    letter, case, mark or markup is set aside: «1. Gate» and «2. Gate»,
    «**Yes**» and «Yes» are other texts (the operator's word, 17 Dec:
    «строго» — every setting-aside was an exception a critic found a hole in)."""
    return " ".join(str(s or "").split())


@lru_cache(maxsize=4096)
def _items_in(root: str, note_id: str, rel: str) -> tuple[dict[str, Any], ...]:
    """The items of one version file; empty when it cannot be read."""
    from .docs_md import resolve_under
    from .notelib import parse
    path = resolve_under(Path(root), rel)
    if path is None or not path.is_file():
        return ()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    return tuple(it for it in parse(note_id, text)["items"] if it["type"] in ("choice", "check", "copy"))


def _opt(o: str) -> str:
    """An option as compared: its text exactly, spaces collapsed. Not its
    case: «Use CargoBin» and «Use cargobin» may name two things."""
    return " ".join(str(o or "").split())


def _key(it: dict[str, Any]) -> str:
    return norm(it["question"] if it["type"] == "choice" else it["text"])


Who = tuple[str, str, str, tuple[str, ...]]


def _who(it: dict[str, Any], *, section: bool) -> Who:
    """Who an item is: its kind, its section (or not), its text and (a
    question) its set of options."""
    opts = tuple(sorted(_opt(o) for o in it.get("options") or ())) if it["type"] == "choice" else ()
    return it["type"], norm(it.get("section") or "") if section else "", _key(it), opts


def carry_map(old: tuple[dict[str, Any], ...], new: tuple[dict[str, Any], ...]) -> dict[int, int]:
    """{position in ``old``: position in ``new``} for each item of ``old``
    that is one of ``new``. Positions, not ids: two items of one version may
    share an id (the same text and options in two sections), and an id
    proves nothing across versions."""
    out: dict[int, int] = {}
    for p, a in enumerate(old):
        if a["type"] == "copy":
            # A copy block is the same block only as written (what was copied is its text).
            q = next((q for q, b in enumerate(new) if b["type"] == "copy" and b.get("id") == a.get("id")), None)
            if q is not None:
                out[p] = q
    olds = [(p, it) for p, it in enumerate(old) if it["type"] in ("choice", "check")]
    news = [(q, it) for q, it in enumerate(new) if it["type"] in ("choice", "check")]

    def count(items: list[tuple[int, dict[str, Any]]], *, section: bool) -> dict[Who, list[int]]:
        got: dict[Who, list[int]] = {}
        for pos, it in items:
            got.setdefault(_who(it, section=section), []).append(pos)
        return got

    old_full, new_full = count(olds, section=True), count(news, section=True)
    for p, a in olds:
        full = _who(a, section=True)
        if len(old_full[full]) != 1:
            continue  # two alike in one section: which one was answered cannot follow
        # No exception for a renamed or removed section: a question moved to
        # another section, or one whose section was renamed, is not provably
        # the same question (the data critic's R4: North → South, both kept).
        there = new_full.get(full, [])
        if len(there) == 1:
            out[p] = there[0]
    return out


@lru_cache(maxsize=4096)
def _step(root: str, note_id: str, rel_a: str, rel_b: str) -> dict[int, int]:
    return carry_map(_items_in(root, note_id, rel_a), _items_in(root, note_id, rel_b))


class Chain:
    """A note's versions, their items and the steps between them. Without
    readable versions (a note older than them) its one version is the
    current text the caller gives."""

    def __init__(self, store: Any, note_id: str, versions: list[dict[str, str]],
                 current: list[dict[str, Any]] | None = None) -> None:
        self.root = str(store.data_root)
        self.note_id = note_id
        self.vs = [v for v in versions if v.get("file")]
        self.bare = None if self.vs else tuple(it for it in current or () if it["type"] in ("choice", "check", "copy"))

    @property
    def last(self) -> int:
        return max(len(self.vs) - 1, 0)

    def items(self, i: int) -> tuple[dict[str, Any], ...]:
        if self.bare is not None:
            return self.bare
        return _items_in(self.root, self.note_id, str(self.vs[i]["file"]))

    def n(self, i: int) -> int:
        if self.bare is not None:
            return 1
        try:
            return int(self.vs[i].get("n") or i + 1)
        except ValueError:
            return i + 1

    def index(self, n: int) -> int | None:
        return next((i for i in range(len(self.vs)) if self.n(i) == n), None) if self.bare is None else 0

    def origin(self, item: str, at: str, version: int | None, section: str | None = None) -> tuple[int, int, bool] | None:
        """(version index, position, whether the id named more than one item
        there) of the item an act was made on: the version the act keeps,
        else the latest version with the item written by then, else the
        earliest with it. A section (a comment keeps one) tells two items
        of one id apart."""
        def at_(i: int) -> list[int]:
            poss = [p for p, it in enumerate(self.items(i)) if it.get("id") == item]
            if section is not None and len(poss) > 1:
                inside = [p for p in poss if norm(self.items(i)[p].get("section") or "") == norm(section)]
                poss = inside or poss
            return poss

        span = range(len(self.vs)) if self.bare is None else range(1)
        i: int | None = None
        if version is not None:
            j = self.index(version)
            if j is not None and at_(j):
                i = j
        if i is None:
            having = [j for j in span if at_(j)]
            if not having:
                return None
            by_then = [j for j in having if self.bare is not None or str(self.vs[j].get("at") or "") <= at]
            i = by_then[-1] if by_then else having[0]
        poss = at_(i)
        return i, poss[0], len(poss) > 1

    def walk(self, i: int, p: int, to: int) -> tuple[int, int, bool]:
        """From position p of version i towards version ``to``: (the version
        index reached, the position there, whether it reached ``to``)."""
        for k in range(i, to):
            step = _step(self.root, self.note_id, str(self.vs[k]["file"]), str(self.vs[k + 1]["file"]))
            if p not in step:
                return k, p, False
            p = step[p]
        return to, p, True


@dataclass
class Placed:
    """Where one act stands in the version asked about."""
    where: str  # "here": on an item of that version · "earlier": on one it does not have · "later": made after it
    version: int  # the index of the version it stands in
    item: dict[str, Any]  # the item there
    value: int | None  # an answer: its option's index there (None: taken back)
    origin_item: dict[str, Any]  # the item as the operator acted on it


def _unique(items: tuple[dict[str, Any], ...], q: int, *, by_section: bool) -> bool:
    """Is the item at q the only one of its id in its version (with a
    section: of its id and section)? The page and a mark know an item by its
    id (a comment by id and section): one that shares it cannot be told apart."""
    it = items[q]
    same = [x for x in items if x.get("id") == it.get("id")
            and (not by_section or norm(x.get("section") or "") == norm(it.get("section") or ""))]
    return len(same) == 1


def place(chain: Chain, act: dict[str, Any], to: int | None = None, *, section: str | None = None) -> Placed | None:
    """Where an act (a mark row; a comment row: section and version) made
    on some version stands in version ``to`` (the current one by default).
    The act always walks the chain from the version it was made on, even
    when its id is in that version: the id may belong to another item now.
    It stands «here» only on an item the version names alone (unique id; a
    comment: id and section) — otherwise it is «earlier»: shown in the
    history, never on an item it may not be on. An answer travels as its
    option's text. None: no version this server reads has its item."""
    to = chain.last if to is None else to
    item, at = str(act.get("item") or ""), str(act.get("at") or "")
    raw = str(act.get("version") or "").strip()
    got = chain.origin(item, at, int(raw) if raw.isdigit() else None, section)
    if got is None:
        return None
    i, p, two = got
    first = chain.items(i)[p]
    value: int | None = None
    said = ""
    if act.get("kind") == "answer":
        v = str(act.get("value") or "").strip()
        opts = list(first.get("options") or [])
        if v.isdigit() and int(v) < len(opts):
            said = _opt(opts[int(v)])
            value = int(v)
    if i > to:
        return Placed("later", i, first, value, first)
    if two:
        # The id names two items of the version it was made on: which one was
        # meant cannot be told; it stays on that version, in the history.
        reached, q, whole = i, p, False
    else:
        reached, q, whole = chain.walk(i, p, to)
    items = chain.items(reached)
    there = items[q]
    if whole and not _unique(items, q, by_section=section is not None):
        whole = False  # it reached an item the page cannot tell from another
    if said:
        names = [_opt(o) for o in there.get("options") or ()]
        value = names.index(said) if said in names else None
    return Placed("here" if whole else "earlier", reached, there, value, first)


def _earlier(chain: Chain, pl: Placed, kind: str, on: Any, at: str) -> dict[str, Any]:
    it = pl.item
    out: dict[str, Any] = {"note_id": chain.note_id, "item": it["id"], "kind": kind, "version": chain.n(pl.version),
                           "section": it.get("section") or "", "at": at}
    if it["type"] == "choice":
        opts = list(it.get("options") or [])
        v = pl.value if pl.value is not None else -1
        out.update(question=it["question"], options=opts, value=v,
                   answer={"number": v + 1, "option": opts[v] if 0 <= v < len(opts) else ""})
    else:
        out.update(text=it["text"], value=bool(on))
    return out


Sink = tuple[str, str, int, int]  # (kind, where, version index, position): one line of the item's history


def sinks(chain: Chain, rows: list[dict[str, Any]], to: int) -> dict[Sink, tuple[dict[str, Any], Placed]]:
    """Every tick and answer placed (place()), the latest act per place
    winning: where each item's last act stands in version ``to``."""
    out: dict[Sink, tuple[dict[str, Any], Placed]] = {}
    for r in rows:
        if r.get("kind") not in ("tick", "answer"):
            continue
        pl = place(chain, r, to)
        if pl is None or pl.where == "later":
            continue
        pos = chain.items(pl.version).index(pl.item)
        out[(str(r.get("kind")), pl.where, pl.version, pos)] = (r, pl)
    return out


def show(chain: Chain, placed: dict[Sink, tuple[dict[str, Any], Placed]], *, history: bool) -> dict[str, Any]:
    """The one step that shows acts: each place's latest act exactly once —
    on its item («here»), or in ``earlier`` (``history``: the current version;
    an earlier version read as it was lists none). A taken-back answer shows
    as no answer."""
    ticks: dict[str, bool] = {}
    answers: dict[str, int] = {}
    earlier: list[dict[str, Any]] = []
    for (kind, where, _v, _pos), (r, pl) in placed.items():
        raw, at = str(r.get("value") or ""), str(r.get("at") or "")
        if kind == "answer" and pl.value is None:
            continue
        if where == "here":
            if kind == "tick":
                ticks[pl.item["id"]] = raw == "1"
            else:
                answers[pl.item["id"]] = int(pl.value or 0)
        elif history:
            earlier.append(_earlier(chain, pl, kind, raw == "1", at))
    return {"ticks": ticks, "answers": answers, "earlier": earlier}


def settle(store: Any, note_id: str, versions: list[dict[str, str]], current: list[dict[str, Any]],
           rows: list[dict[str, str]], to: int | None = None) -> dict[str, Any]:
    """The marks of one note on the items of version ``to`` (the current one
    by default), every act placed by place() and shown once by show(); the
    acts left on earlier versions are listed under ``earlier`` (the current
    version only). An earlier version shows the acts made on it or before
    it, not those made after. Copies: as written."""
    chain = Chain(store, note_id, versions, current)
    target = chain.last if to is None else to
    out = show(chain, sinks(chain, rows, target), history=to is None)
    copied: dict[str, str] = {}
    for r in rows:
        if r.get("kind") == "copy":
            pl = place(chain, r, target)
            if pl is not None and pl.where == "here":
                copied[pl.item["id"]] = str(r.get("at") or "")
    return {"ticks": out["ticks"], "answers": out["answers"], "copied": copied, "earlier": out["earlier"]}


def describe(chain: Chain, rows: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """note_write's refusal, one line per place whose latest act is one of
    ``new`` — the same placing and the same showing as the page's, so the
    refusal says what the page shows."""
    ids = {id(r) for r in new}
    out = []
    for (kind, where, v, _pos), (r, pl) in sinks(chain, rows, chain.last).items():
        if id(r) not in ids:
            continue
        it = pl.item
        line: dict[str, Any] = {"section": it.get("section") or "", "at": r.get("at") or ""}
        if where != "here":
            line["earlier_version"] = f"v{chain.n(v)}"
        if kind == "answer":
            opts = list(it.get("options") or [])
            line.update(question=it.get("question", ""), options=opts,
                        answer=None if pl.value is None else {"number": pl.value + 1, "option": opts[pl.value]})
        else:
            line.update(item=it.get("text", ""), ticked=str(r.get("value") or "") == "1")
        out.append(line)
    return out


def settle_comments(store: Any, note_id: str, versions: list[dict[str, str]], current: list[dict[str, Any]],
                    comments: list[dict[str, Any]], to: int | None = None) -> list[dict[str, Any]]:
    """Each comment on an item, placed like a mark (its version and section
    tell where it was written): one the version ``to`` (the current one by
    default) carries is shown under that item (``item_was`` keeps the id it
    was written on); every other comment on an item says so —
    ``earlier_version``, the version it stands on — and the page lists it only
    among the comments from earlier versions, never under an item: two
    questions of two versions can share an id and a section («Route?» with
    «A|B», «C» and with «A», «B|C»; the data critic's R6), so the pair alone
    does not tell. Comments written after ``to`` are left out of an earlier
    version read as it was."""
    chain = Chain(store, note_id, versions, current)
    target = chain.last if to is None else to
    out = []
    for c in comments:
        item = str(c.get("item") or "")
        try:
            written = int(c.get("version") or 0)
        except (TypeError, ValueError):
            written = 0
        if to is not None and written and chain.index(written) is not None and (chain.index(written) or 0) > target:
            continue
        if not item or ":s:" in item:
            out.append(c)
            continue
        pl = place(chain, {**c, "kind": "comment"}, target, section=str(c.get("section") or ""))
        if pl is not None and pl.where == "here":
            sec = pl.item.get("section") or ""
            moved = {"item": pl.item["id"], "item_was": item} if pl.item["id"] != item else {}
            out.append({**c, **moved, "section": sec} if (moved or c.get("section") != sec) else c)
        else:
            stands = chain.n(pl.version) if pl is not None else (written or 1)
            out.append({**c, "earlier_version": stands})
    return out
