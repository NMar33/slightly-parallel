"""The operator's answers across note versions, generated (tk_0e955550, R4).

Random notes whose questions and checklist lines repeat, random chains of
versions — numbers put on and taken off, sections and items swapped,
sections renamed, texts changed and changed back, options reordered or
recased, items deleted and duplicated — and the operator's acts on random
versions, in random order. After each chain every reader of the marks is
compared with a reference written here from the rule alone:

- (I1) conservation: each item's latest act is shown exactly once — on one
  item of the version read, or in the history; never twice, never not at all;
- (I2) identity: an act stands on an item only when that item's section,
  text and options are the ones it answered, as written (spaces trimmed
  and collapsed, nothing else; the options' order is free) — no exception
  for a renamed section, a renumbered question or a moved item — and only
  when the version names that item alone; two alike take no carry.

Readers: the page (notecarry.settle on the current version and on every
earlier one), the comments (settle_comments) and note_write's refusal
(describe) — the refusal must say what the page shows. A failure names its
seed: SP_NOTE_GEN_SEED=<seed> replays that one chain. Duplicates in one
version are written straight to the version files (note_write refuses them
since R4; notes written before it may hold them). Every record is invented.
"""

from __future__ import annotations

import inspect
import os
import random
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend import notecarry as C
from backend import notelib as N

CHAINS = int(os.environ.get("SP_NOTE_GEN_CHAINS", "2400"))
ONLY = os.environ.get("SP_NOTE_GEN_SEED")
PARTS = 8

# Pairs that differ only by a prefix, a number, case, the closing mark or markup: each is another text.
QUESTIONS = ["Open the gate at night?", "open the gate at night?", "Open the gate at night", "**Open the gate at night?**",
             "Open the gate at noon?", "Paint the marker?", "Ring the bell?"]
# Two sets whose question and options join to the same text, so to the same id (R6: «A|B», «C» and «A», «B|C»).
OPTIONS = [["Yes", "No"], ["Green", "Red", "White"], ["Use CargoBin", "Use the mirror"], ["A|B", "C"], ["A", "B|C"]]
LINES = ["Test the ramp lever", "Check the lamp", "Check the lamp.", "check the lamp", "Check the lamps"]
SECTIONS = ["North", "South", "A. Gate", "B. Gate", "1. Gate", "2. Gate", "gate"]

# ---------------------------------------------------------------- the rule, written here alone

_NUM = re.compile(r"^\s*\d{1,3}\.\s+")  # the generator's own numbering, put on and taken off


def _norm(s: str) -> str:
    """As written: spaces trimmed and collapsed, nothing else."""
    return " ".join((s or "").split())


def _who(it: dict, section: bool) -> tuple:
    opts = tuple(sorted(" ".join(o.split()) for o in it.get("options") or ())) if it["type"] == "choice" else ()
    text = it["question"] if it["type"] == "choice" else it["text"]
    return it["type"], _norm(it.get("section") or "") if section else "", _norm(text), opts


def _ref_step(old: list[dict], new: list[dict]) -> dict[int, int]:
    def where(items: list[dict], section: bool) -> dict[tuple, list[int]]:
        got: dict[tuple, list[int]] = {}
        for i, it in enumerate(items):
            got.setdefault(_who(it, section), []).append(i)
        return got

    of, nf = where(old, True), where(new, True)
    out = {}
    for p, it in enumerate(old):
        there = nf.get(_who(it, True), [])
        if len(of[_who(it, True)]) == 1 and len(there) == 1:
            out[p] = there[0]
    return out


def _ref_place(vs: list[list[dict]], act: dict, to: int, section: str | None = None):
    """(where, version, position, option text or None) by the rule."""
    i = act["v"]
    if i > to:
        return None
    poss = [p for p, it in enumerate(vs[i]) if it["id"] == act["item"]
            and (section is None or _norm(it["section"]) == _norm(section))]
    if not poss:
        return None
    said = None
    if act["kind"] == "answer" and act["value"] != "":
        said = " ".join(vs[i][poss[0]]["options"][int(act["value"])].split())
    if len(poss) > 1:
        return "earlier", i, poss[0], said
    p, k = poss[0], i
    while k < to:
        step = _ref_step(vs[k], vs[k + 1])
        if p not in step:
            return "earlier", k, p, said
        p, k = step[p], k + 1
    it = vs[to][p]
    alone = [x for x in vs[to] if x["id"] == it["id"] and (section is None or _norm(x["section"]) == _norm(it["section"]))]
    return ("here" if len(alone) == 1 else "earlier"), to, p, said


def _ref_page(vs: list[list[dict]], acts: list[dict], to: int) -> dict[str, Any]:
    sinks: dict[tuple, tuple[dict, tuple]] = {}
    for a in acts:
        got = _ref_place(vs, a, to)
        if got is not None:
            sinks[(a["kind"], got[0], got[1], got[2])] = (a, got)
    answers, ticks, earlier = {}, {}, []
    for (kind, where, v, p), (a, (_w, _v, _p, said)) in sinks.items():
        it = vs[v][p]
        if kind == "answer":
            if said is None:
                continue
            idx = [" ".join(o.split()) for o in it["options"]].index(said)
            if where == "here":
                answers[it["id"]] = idx
            else:
                earlier.append(("answer", v + 1, it["section"], it["question"], it["options"][idx]))
        else:
            on = a["value"] == "1"
            if where == "here":
                ticks[it["id"]] = on
            else:
                earlier.append(("tick", v + 1, it["section"], it["text"], on))
    return {"answers": answers, "ticks": ticks, "earlier": Counter(earlier)}


# ---------------------------------------------------------------- the generator


def _render(sections: list[dict]) -> str:
    out = ["# Gates", ""]
    for sec in sections:
        out += [f"## {sec['title']}", ""]
        for it in sec["items"]:
            if it["kind"] == "choice":
                out += [f"```choice {it['text']}", *[f"{i}. {o}" for i, o in enumerate(it["options"], 1)], "```", ""]
            else:
                out += [f"- [ ] {it['text']}", ""]
    return "\n".join(out) + "\n"


def _fresh(rnd: random.Random) -> dict:
    if rnd.random() < 0.6:
        return {"kind": "choice", "text": rnd.choice(QUESTIONS), "options": list(rnd.choice(OPTIONS)), "was": []}
    return {"kind": "check", "text": rnd.choice(LINES), "options": [], "was": []}


def _numbers(sections: list[dict], on: bool) -> None:
    n = 0
    for sec in sections:
        for it in sec["items"]:
            n += 1
            bare = _NUM.sub("", it["text"])
            it["text"] = f"{n}. {bare}" if on else bare


def _mutate(rnd: random.Random, sections: list[dict]) -> None:
    items = [(s, i) for s in sections for i in range(len(s["items"]))]
    op = rnd.choice(["numbers", "swap sections", "swap items", "move", "rename", "change", "revert", "permute",
                     "recase", "delete", "duplicate", "add"])
    if op == "numbers":
        _numbers(sections, on=not any(_NUM.match(it["text"]) for s in sections for it in s["items"]))
    elif op == "swap sections" and len(sections) > 1:
        a, b = rnd.sample(range(len(sections)), 2)
        sections[a], sections[b] = sections[b], sections[a]
    elif op == "swap items":
        sec = rnd.choice(sections)
        if len(sec["items"]) > 1:
            a, b = rnd.sample(range(len(sec["items"])), 2)
            sec["items"][a], sec["items"][b] = sec["items"][b], sec["items"][a]
    elif op == "move" and items and len(sections) > 1:
        # One item to another section that stays (the data critic's R4: North → South, both kept).
        sec, i = rnd.choice(items)
        it = sec["items"].pop(i)
        rnd.choice([x for x in sections if x is not sec])["items"].append(it)
    elif op == "rename":
        sec = rnd.choice(sections)
        sec["title"] = rnd.choice([t for t in SECTIONS if t not in {s["title"] for s in sections}] or ["Lower"])
    elif op in ("change", "revert") and items:
        sec, i = rnd.choice(items)
        it = sec["items"][i]
        pool = QUESTIONS if it["kind"] == "choice" else LINES
        new = rnd.choice(it["was"]) if op == "revert" and it["was"] else rnd.choice(pool)
        it["was"].append(it["text"])
        it["text"] = new
    elif op == "permute" and items:
        sec, i = rnd.choice(items)
        rnd.shuffle(sec["items"][i]["options"])
    elif op == "recase" and items:
        sec, i = rnd.choice(items)
        opts = sec["items"][i]["options"]
        if opts:
            j = rnd.randrange(len(opts))
            opts[j] = opts[j].lower() if opts[j] != opts[j].lower() else opts[j].title()
    elif op == "delete" and len(items) > 1:
        sec, i = rnd.choice(items)
        del sec["items"][i]
    elif op == "duplicate" and items:
        sec, i = rnd.choice(items)
        copy = {**sec["items"][i], "options": list(sec["items"][i]["options"]), "was": []}
        rnd.choice(sections)["items"].append(copy)
    elif op == "add":
        rnd.choice(sections)["items"].append(_fresh(rnd))


def _chain(seed: int, root: Path) -> tuple[Any, list[dict], list[list[dict]], list[dict], list[dict]]:
    rnd = random.Random(seed)
    sections = [{"title": t, "items": [_fresh(rnd) for _ in range(rnd.randint(1, 3))]}
                for t in rnd.sample(SECTIONS, rnd.randint(1, 3))]
    if rnd.random() < 0.5:
        _numbers(sections, on=True)
    nid = "nt_9e9e9e9e"
    versions, parsed = [], []
    for n in range(1, rnd.randint(2, 6) + 1):
        if n > 1:
            for _ in range(rnd.randint(1, 3)):
                _mutate(rnd, sections)
        rel = f"note_details/{nid}/v{n:03d}.md"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        text = _render(sections)
        (root / rel).write_text(text, encoding="utf-8")
        versions.append({"n": str(n), "at": f"2026-12-15T10:{n:02d}:00", "file": rel})
        parsed.append([it for it in N.parse(nid, text)["items"] if it["type"] in ("choice", "check")])
    acts, comments = [], []
    for k in range(rnd.randint(1, 8)):
        v = rnd.randrange(len(parsed))
        if not parsed[v]:
            continue
        it = rnd.choice(parsed[v])
        if it["type"] == "choice":
            value = "" if rnd.random() < 0.1 else str(rnd.randrange(len(it["options"])))
            acts.append({"kind": "answer", "item": it["id"], "value": value, "v": v})
        else:
            acts.append({"kind": "tick", "item": it["id"], "value": rnd.choice(["1", "0"]), "v": v})
        if rnd.random() < 0.3:
            comments.append({"id": f"nc_{k}", "item": it["id"], "section": it["section"], "v": v, "version": v + 1,
                             "at": f"2026-12-15T11:{k:02d}:00", "text": f"comment {k}", "label": ""})
    rows = [{"id": f"nm_{k}", "note_id": nid, "item": a["item"], "kind": a["kind"], "value": a["value"],
             "at": f"2026-12-15T11:{k:02d}:00", "actor": "operator", "version": str(a["v"] + 1)} for k, a in enumerate(acts)]
    return SimpleNamespace(data_root=root), versions, parsed, list(zip(acts, rows)), comments


def _page(settled: dict, vs: list[list[dict]]) -> dict[str, Any]:
    earlier = Counter()
    for e in settled.get("earlier", []):
        if e["kind"] == "answer":
            earlier[("answer", e["version"], e["section"], e["question"], e["answer"]["option"])] += 1
        else:
            earlier[("tick", e["version"], e["section"], e["text"], bool(e["value"]))] += 1
    return {"answers": dict(settled["answers"]), "ticks": dict(settled["ticks"]), "earlier": earlier}


def _check(seed: int, tmp: Path) -> None:
    store, versions, vs, pairs, comments = _chain(seed, tmp / f"s{seed}")
    acts, rows = [a for a, _ in pairs], [r for _, r in pairs]
    nid = "nt_9e9e9e9e"
    last = len(vs) - 1
    current = N.parse(nid, (store.data_root / versions[-1]["file"]).read_text(encoding="utf-8"))["items"]
    where = f"seed {seed} (SP_NOTE_GEN_SEED={seed})"

    # The page on the current version: I1 and I2 against the reference.
    got = _page(C.settle(store, nid, versions, current, rows), vs)
    want = _ref_page(vs, acts, last)
    assert got == want, f"{where}: the page — got {got}, the rule says {want}"

    # Each earlier version read as it was: the acts on it or before it, on its own items.
    if "to" in inspect.signature(C.settle).parameters:
        for j in range(last):
            items = N.parse(nid, (store.data_root / versions[j]["file"]).read_text(encoding="utf-8"))["items"]
            old = C.settle(store, nid, versions, items, rows, to=j)
            ref = _ref_page(vs, acts, j)
            assert (old["answers"], old["ticks"]) == (ref["answers"], ref["ticks"]), \
                f"{where}: v{j + 1} read as it was — got {old['answers']} {old['ticks']}, the rule says {ref}"

    # The comments: each one once, drawn under an item only where the rule
    # puts it — in the current version and in every earlier one read as it
    # was — and otherwise in the history (the page draws one marked with
    # earlier_version only there; R6: two questions can share an id and a section).
    for j in range(last + 1):
        items = N.parse(nid, (store.data_root / versions[j]["file"]).read_text(encoding="utf-8"))["items"]
        kw = {"to": j} if j != last and "to" in inspect.signature(C.settle_comments).parameters else {}
        if j != last and not kw:
            continue
        placed = C.settle_comments(store, nid, versions, items, [dict(c) for c in comments], **kw)
        made = [c for c in comments if c["v"] <= j]
        by_id = {x["id"]: x for x in placed}
        assert sorted(by_id) == sorted(c["id"] for c in made) and len(placed) == len(made), \
            f"{where}: v{j + 1} comments {sorted(by_id)} for {sorted(c['id'] for c in made)}"
        for c in made:
            shown = by_id[c["id"]]
            under = shown.get("earlier_version") is None
            ref = _ref_place(vs, {**c, "kind": "comment"}, j, section=c["section"])
            if ref is not None and ref[0] == "here":
                it = vs[j][ref[2]]
                assert under and (shown["item"], shown["section"]) == (it["id"], it["section"]), \
                    f"{where}: v{j + 1} comment {c['id']} should be under «{it['section']}»"
            else:
                assert not under, f"{where}: v{j + 1} comment {c['id']} drawn under an item, the rule puts it in the history"
                assert (shown["item"], shown["section"]) == (c["item"], c["section"]), f"{where}: comment {c['id']} moved"

    # note_write's refusal says what the page shows.
    if hasattr(C, "describe"):
        lines = C.describe(C.Chain(store, nid, versions, current), rows, rows)
        said = Counter()
        for x in lines:
            if "question" in x and x.get("answer"):
                said[("answer", x.get("earlier_version", ""), x["section"], x["question"], x["answer"]["option"])] += 1
            elif "item" in x:
                said[("tick", x.get("earlier_version", ""), x["section"], x["item"], x["ticked"])] += 1
        shown = Counter()
        for (kind, v, sec, text, val), k in want["earlier"].items():
            shown[(kind, f"v{v}", sec, text, val)] += k
        for item_id, idx in want["answers"].items():
            it = next(x for x in vs[last] if x["id"] == item_id)
            shown[("answer", "", it["section"], it["question"], it["options"][idx])] += 1
        for item_id, on in want["ticks"].items():
            it = next(x for x in vs[last] if x["id"] == item_id)
            shown[("tick", "", it["section"], it["text"], on)] += 1
        assert said == shown, f"{where}: the refusal says {said}, the page shows {shown}"


def _seeds(part: int) -> list[int]:
    if ONLY:
        return [int(ONLY)] if part == 0 else []
    return [s for s in range(CHAINS) if s % PARTS == part]


@pytest.mark.parametrize("part", range(PARTS))
def test_generated_chains_keep_every_answer_once_and_on_its_own_item(part: int, tmp_path: Path) -> None:
    C._items_in.cache_clear()
    C._step.cache_clear()
    for seed in _seeds(part):
        _check(seed, tmp_path)


def test_the_generator_makes_the_cases_it_is_meant_to() -> None:
    """Duplicates in one version, swapped sections, renamed ones and close
    texts all occur among the chains: the generator reaches the classes the
    critics found."""
    import tempfile
    seen = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        for seed in range(300):
            _store, _versions, vs, _pairs, _c = _chain(seed, Path(tmp) / f"s{seed}")
            for k in range(len(vs)):
                ids = Counter(it["id"] for it in vs[k])
                if any(n > 1 for n in ids.values()):
                    seen["alike in one version"] += 1
                texts = Counter(_norm(it.get("question") or it.get("text") or "") for it in vs[k])
                if any(n > 1 for n in texts.values()):
                    seen["alike text"] += 1
            for k in range(1, len(vs)):
                if [it["section"] for it in vs[k]] != [it["section"] for it in vs[k - 1]]:
                    seen["sections changed"] += 1
    assert all(seen[k] > 10 for k in ("alike in one version", "alike text", "sections changed")), seen
