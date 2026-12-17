"""The operator's answers, ticks and comments in a note survive its next
versions (tk_0e955550, notecarry.py).

The promise: an answer, a tick or a comment never vanishes. When the new
version has the same question (renumbered, recased, moved, its options
reordered) or one close in text with the same options, the act stands on
it; otherwise it is shown as an answer to the earlier version, with that
question's text. note_write names the acts a version left behind, and
refuses a version over acts its chat has not read, listing them. notes
{id, answers: true} gives only the answers. Every record here is invented."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend import mcp
from backend import notecarry as C
from backend import notelib as N
from backend.actors import AGENT_REFUSED
from tests.test_notes import notes_env

@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    yield from notes_env(tmp_path, monkeypatch)


V1 = """# Harbour lights: what to keep

The keeper's questions before the winter season.

## Lamps

```choice Lamp colour at the pier head?
1. Green
2. Red
3. White
```

```choice Keep the fog horn on a timer?
1. Yes, every two minutes
2. No, by hand
```

```choice Who holds the spare keys
1. The harbour office
2. The keeper
```

## Steps

- [ ] Paint the railing
- [ ] Check the batteries
"""


def _items(c, nid: str) -> list[dict]:
    return N.parse(nid, c.get(f"/api/notes/{nid}/full").json()["body"])["items"]


def _id(items: list[dict], start: str) -> str:
    return next(i["id"] for i in items if (i.get("question") or i.get("text") or "").startswith(start))


def _answer(c, nid: str, item: str, value, version: int | None = None) -> None:
    body = {"item": item, "kind": "answer", "value": value, **({"version": version} if version else {})}
    r = c.post(f"/api/notes/{nid}/marks", json=body)
    assert r.status_code == 200, r.text


def _tick(c, nid: str, item: str, on: bool) -> None:
    r = c.post(f"/api/notes/{nid}/marks", json={"item": item, "kind": "tick", "value": on})
    assert r.status_code == 200, r.text


def _new(tr, text: str = V1) -> str:
    return tr.call("note_write", {"text": text, "kind": "review"})["id"]


def _next(tr, nid: str, text: str) -> dict:
    tr.call("notes", {"id": nid})  # the author reads the answers first
    return tr.call("note_write", {"id": nid, "text": text, "kind": "review"})


def _answers(tr, nid: str) -> dict[str, dict | None]:
    back = tr.call("notes", {"id": nid})
    return {x["question"]: x["answer"] for x in back["operator"] if "question" in x}


def test_a_question_left_as_written_keeps_its_answer_and_a_renumbered_one_does_not(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    _answer(c, nid, _id(items, "Lamp colour"), 1)
    _answer(c, nid, _id(items, "Keep the fog horn"), 0)
    out = _next(tr, nid, V1.replace("before the winter season", "before the spring"))
    assert "orphaned" not in out and out["open"]["answered"] == 2
    assert _answers(tr, nid) == {
        "Lamp colour at the pier head?": {"number": 2, "option": "Red"},
        "Keep the fog horn on a timer?": {"number": 1, "option": "Yes, every two minutes"},
        "Who holds the spare keys": None}
    # Numbered, recased, a mark added: other texts, as written. The answers stay on v2, in the history.
    v3 = (V1.replace("```choice Lamp", "```choice 1. Lamp").replace("```choice Keep", "```choice 2. keep")
          .replace("```choice Who holds the spare keys", "```choice 3. Who holds the spare keys?"))
    out = _next(tr, nid, v3)
    assert sorted((o["question"], o["version"]) for o in out["orphaned"]) == [
        ("Keep the fog horn on a timer?", 2), ("Lamp colour at the pier head?", 2)]
    assert all(v is None for v in _answers(tr, nid).values())
    assert c.get("/api/notes/feed").json()["marks"]["answers"] == {}


def test_questions_moved_and_reordered_options_keep_their_answers(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    _answer(c, nid, _id(items, "Lamp colour"), 2)  # White
    _answer(c, nid, _id(items, "Who holds"), 1)  # The keeper
    lamp = V1[V1.index("```choice Lamp"):V1.index("```choice Keep")]
    keys = V1[V1.index("```choice Who"):V1.index("## Steps")]
    moved = V1.replace(lamp, "").replace(keys, "")
    moved = moved.replace("## Steps", keys.replace("1. The harbour office\n2. The keeper",
                                                   "1. The keeper\n2. The harbour office") + lamp.replace(
        "1. Green\n2. Red\n3. White", "1. White\n2. Green\n3. Red") + "## Steps")
    _next(tr, nid, moved)
    assert _answers(tr, nid) == {
        "Keep the fog horn on a timer?": None,
        "Who holds the spare keys": {"number": 1, "option": "The keeper"},
        "Lamp colour at the pier head?": {"number": 1, "option": "White"}}


def test_changed_options_and_a_removed_question_show_as_answers_to_the_earlier_version(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    _answer(c, nid, _id(items, "Lamp colour"), 0)  # Green
    _answer(c, nid, _id(items, "Keep the fog horn"), 1)  # No, by hand
    v2 = V1.replace("3. White", "3. Amber")
    horn = V1[V1.index("```choice Keep"):V1.index("```choice Who")]
    v2 = v2.replace(horn, "")
    out = _next(tr, nid, v2)
    assert sorted(o["question"] for o in out["orphaned"]) == ["Keep the fog horn on a timer?", "Lamp colour at the pier head?"]
    assert "earlier version" in out["orphaned_line"]
    back = tr.call("notes", {"id": nid})
    assert all(x["answer"] is None for x in back["operator"] if "question" in x)
    assert sorted((e["question"], e["answer"]["option"], e["version"]) for e in back["earlier"]) == [
        ("Keep the fog horn on a timer?", "No, by hand", 1), ("Lamp colour at the pier head?", "Green", 1)]
    feed = c.get("/api/notes/feed").json()
    lamp = next(e for e in feed["marks"]["earlier"] if e["question"].startswith("Lamp"))
    assert lamp["options"] == ["Green", "Red", "White"] and lamp["value"] == 0 and lamp["section"] == "Lamps"
    # A later version that writes the question as v1 had it does not take the answer back from
    # v1: the chain is walked from where it was given (an id proves nothing), and v2 broke it.
    _next(tr, nid, V1)
    assert _answers(tr, nid)["Lamp colour at the pier head?"] is None
    assert ("Lamp colour at the pier head?", 1) in [(e["question"], e["version"]) for e in tr.call("notes", {"id": nid})["earlier"]]


def test_checklist_ticks_follow_the_same_line_and_a_rewritten_line_shows_as_earlier(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    _tick(c, nid, _id(items, "Paint the railing"), True)
    _tick(c, nid, _id(items, "Check the batteries"), True)
    out = _next(tr, nid, V1.replace("Check the batteries", "Replace the batteries"))
    assert [o["item"] for o in out["orphaned"]] == ["Check the batteries"]
    back = tr.call("notes", {"id": nid})
    assert {x["item"]: x["ticked"] for x in back["operator"] if "item" in x} == {
        "Paint the railing": True, "Replace the batteries": False}
    assert [(e["item"], e["ticked"], e["version"]) for e in back["earlier"]] == [("Check the batteries", True, 1)]
    # An untick on the carried line is the latest act and wins.
    _tick(c, nid, _id(_items(c, nid), "Paint the railing"), False)
    assert not c.get("/api/notes/feed").json()["marks"]["ticks"][_id(_items(c, nid), "Paint the railing")]
    # «1. paint the railing.» is another line: the tick does not move onto it.
    out = _next(tr, nid, V1.replace("Check the batteries", "Replace the batteries").replace(
        "- [ ] Paint the railing", "- [ ] 1. paint the railing."))
    assert [(o["item"], o["ticked"]) for o in out["orphaned"]] == [("Paint the railing", False)]


def test_close_text_is_not_the_same_question(env) -> None:
    """The data critic's R1 cases: close in text, other questions. The answer
    stays on the version it was given on."""
    tr, c, *_ = env
    for old, new in [("Enable automatic renewal for project A?", "Enable automatic renewal for project B?"),
                     ("Enable automatic renewal?", "Do not enable automatic renewal?")]:
        text = "# Renewals\n\n## Ask\n\n```choice {q}\n1. Yes\n2. No\n```\n"
        nid = _new(tr, text.format(q=old))
        _answer(c, nid, _items(c, nid)[0]["id"], 0)
        out = _next(tr, nid, text.format(q=new))
        assert [(o["question"], o["answer"]["option"]) for o in out["orphaned"]] == [(old, "Yes")]
        assert _answers(tr, nid) == {new: None}


def test_close_question_with_other_options_is_not_guessed(env) -> None:
    tr, c, *_ = env
    nid = _new(tr, "# Pier\n\n```choice Lamp colour at the pier head?\n1. Green\n2. Red\n```\n")
    _answer(c, nid, _items(c, nid)[0]["id"], 0)
    out = _next(tr, nid, "# Pier\n\n```choice Lamp colour at the pier head?\n1. Green light\n2. Red\n```\n")
    assert [o["question"] for o in out["orphaned"]] == ["Lamp colour at the pier head?"]


def test_carry_map_pairs_only_the_same_question_with_the_same_options() -> None:
    def q(i: str, text: str, *opts: str) -> dict:
        return {"type": "choice", "id": i, "question": text, "options": list(opts)}
    old = (q("a", "Paint the pier?", "Blue", "Red"), q("b", "Paint the pier?", "Now", "Later"))
    # The two read alike: each goes to the one with its own options, whatever their order.
    new = (q("c", "Paint the pier?", "Later", "Now"), q("d", "Paint the pier?", "Red", "Blue"))
    assert C.carry_map(old, new) == {0: 1, 1: 0}  # positions: a → d, b → c
    # Written otherwise (a number, case, the mark): another question.
    assert C.carry_map(old[:1], (q("c", "1. Paint the pier?", "Blue", "Red"),)) == {}
    assert C.carry_map(old[:1], (q("c", "paint the pier?", "Blue", "Red"),)) == {}
    assert C.carry_map(old[:1], (q("c", "Paint the pier", "Blue", "Red"),)) == {}
    # Spaces at the edges and inside do not make another question.
    assert C.carry_map(old[:1], (q("c", "  Paint   the pier? ", "Blue", "Red"),)) == {0: 0}
    # Two old ones, one new one alike: which of them it is would be a guess.
    assert C.carry_map((q("a", "Paint?", "Y", "N"), q("b", "Paint?", "Y", "N")), (q("c", "Paint?", "Y", "N"),)) == {}


def test_alike_questions_in_sections_that_swap_keep_their_own_answers(env) -> None:
    """Critic R1 case 3: alike questions with Yes/No in North and in South,
    different answers; the next version swaps the sections. Written as
    before, each keeps its own answer."""
    tr, c, *_ = env
    sec = "## {s}\n\n```choice Open the gate at night{q}\n1. Yes\n2. No\n```\n"
    nid = _new(tr, "# Gates\n\n" + sec.format(s="North", q="?") + "\n" + sec.format(s="South", q=""))
    north, south = (i["id"] for i in _items(c, nid))
    _answer(c, nid, north, 0)
    _answer(c, nid, south, 1)
    _next(tr, nid, "# Gates\n\n" + sec.format(s="South", q="") + "\n" + sec.format(s="North", q="?"))
    got = {x["section"]: x["answer"]["option"] for x in tr.call("notes", {"id": nid})["operator"] if "question" in x}
    assert got == {"North": "Yes", "South": "No"}


def test_an_option_whose_case_changed_is_another_option(env) -> None:
    """Critic R1 case 4: «Use CargoBin» and «Use cargobin» may name two things."""
    tr, c, *_ = env
    text = "# Tools\n\n```choice Which package store?\n1. {a}\n2. Use the mirror\n```\n"
    nid = _new(tr, text.format(a="Use CargoBin"))
    _answer(c, nid, _items(c, nid)[0]["id"], 0)
    out = _next(tr, nid, text.format(a="Use cargobin"))
    assert [(o["question"], o["answer"]["option"]) for o in out["orphaned"]] == [("Which package store?", "Use CargoBin")]


def test_reordered_options_move_the_answer_with_its_text(env) -> None:
    """The data critic's control: Red was option 2 and is option 1 now."""
    tr, c, *_ = env
    text = "# Pier\n\n```choice Lamp colour?\n1. {a}\n2. {b}\n```\n"
    nid = _new(tr, text.format(a="Green", b="Red"))
    _answer(c, nid, _items(c, nid)[0]["id"], 1)
    _next(tr, nid, text.format(a="Red", b="Green"))
    assert _answers(tr, nid) == {"Lamp colour?": {"number": 1, "option": "Red"}}


def test_the_case_of_a_renumbered_note_with_three_new_questions(env) -> None:
    """The 15 Dec shape: two answers and a comment on v2; v3 numbers the three
    questions and adds three new ones. Numbered, they are other texts: the
    answers show as answers to v2, once each; the comment stays where it was
    written. Nothing is lost."""
    tr, c, *_ = env
    v2 = """# Lighthouse window: before and after

## Questions

```choice Beacon: one field with a list and a search?
1. Yes, keep it
2. Back to a row of buttons while there are few
```

```choice The window hangs from the top of the page?
1. Yes, from the top
2. Back to the centre
```

```choice The tab's name
1. Log of the light
2. Lamp history
```
"""
    nid = _new(tr, v2)
    items = _items(c, nid)
    _answer(c, nid, _id(items, "The window hangs"), 0)
    _answer(c, nid, _id(items, "The tab's name"), 0)
    said = c.post(f"/api/notes/{nid}/comments", json={
        "item": _id(items, "Beacon"), "section": "Questions", "text": "a row of buttons while there are at most three"})
    assert said.status_code == 200
    v3 = (v2.replace("```choice Beacon", "```choice 1. Beacon").replace("```choice The window", "```choice 2. The window")
          .replace("```choice The tab's", "```choice 3. The tab's")
          + "\n```choice 4. Focus mode for comments: where?\n1. Everywhere\n2. Only in windows\n```\n")
    out = _next(tr, nid, v3)
    assert sorted((o["question"], o["answer"]["option"], o["version"]) for o in out["orphaned"]) == [
        ("The tab's name", "Log of the light", 1), ("The window hangs from the top of the page?", "Yes, from the top", 1)]
    assert all(v is None for v in _answers(tr, nid).values())
    (comment,) = c.get("/api/notes/feed").json()["comments"]
    assert comment["item"] == _id(items, "Beacon") and "item_was" not in comment


def test_a_comment_on_a_removed_question_stays_with_its_label(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    c.post(f"/api/notes/{nid}/comments", json={"item": _id(items, "Who holds"), "section": "Lamps", "text": "ask the office"})
    keys = V1[V1.index("```choice Who"):V1.index("## Steps")]
    _next(tr, nid, V1.replace(keys, ""))
    (comment,) = c.get("/api/notes/feed").json()["comments"]
    assert comment["item"] == _id(items, "Who holds") and comment["label"] == "Who holds the spare keys"
    assert "item_was" not in comment


def test_a_version_over_answers_its_chat_has_not_read_is_refused_with_the_answers(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    tr.call("notes", {"id": nid})
    _answer(c, nid, _id(items, "Lamp colour"), 1)
    _tick(c, nid, _id(items, "Paint the railing"), True)
    c.post(f"/api/notes/{nid}/comments", json={"item": _id(items, "Keep the fog horn"), "section": "Lamps",
                                               "text": "only in fog, not at night"})
    v2 = V1.replace("Who holds the spare keys", "Who keeps the spare keys")
    with pytest.raises(mcp.ApiError) as refused:
        tr.call("note_write", {"id": nid, "text": v2, "kind": "review", "base": 1})
    said = str(refused.value)
    assert "Nothing was written" in said
    assert "«Lamp colour at the pier head?» (in «Lamps») → 2. Red" in said
    assert "«Paint the railing» (in «Steps») ticked" in said
    assert "comment on «Keep the fog horn on a timer?» (v1): only in fog, not at night" in said
    assert c.get(f"/api/notes/{nid}/full").json()["versions"] == 1
    # The refusal was the read: the same call now goes through.
    assert tr.call("note_write", {"id": nid, "text": v2, "kind": "review", "base": 1})["version"] == 2


def test_order_is_by_count_not_clock_after_a_restart_or_for_another_chat(env, monkeypatch) -> None:
    """The data critic's R1 case 3: v1 and an answer in the same second, then
    the read forgotten (a restart) or a second chat that never read: the
    answer is new to it. No stamps are compared: every clock reads one second."""
    tr, c, _root, _task, who = env
    monkeypatch.setattr(N, "now_iso", lambda: "2026-12-15T10:00:00")
    nid = _new(tr)
    _answer(c, nid, _id(_items(c, nid), "Lamp colour"), 0)
    monkeypatch.setattr(N, "_SEEN", {})
    with pytest.raises(mcp.ApiError, match="«Lamp colour at the pier head\\?» \\(in «Lamps»\\) → 1. Green"):
        tr.call("note_write", {"id": nid, "text": V1 + "\nOne more.\n", "kind": "review", "base": 1})
    assert tr.call("note_write", {"id": nid, "text": V1 + "\nOne more.\n", "kind": "review", "base": 1})["version"] == 2
    _chat_in(env, "alpha", "cc-notes003")
    who.update(agent_id="cc-notes003")
    with pytest.raises(mcp.ApiError, match="Lamp colour at the pier head"):
        tr.call("note_write", {"id": nid, "text": V1, "kind": "review", "base": 2})
    # Nothing new since this chat's refusal: through.
    assert tr.call("note_write", {"id": nid, "text": V1, "kind": "review", "base": 2})["version"] == 3


def _chat_in(env, project: str, agent: str) -> None:
    from tests.test_notes import _chat
    _chat(env[2], project, agent)
    env[1].app.state.store.rebuild()


def test_two_questions_that_read_alike_are_both_listed(env) -> None:
    """R1 case 4: a refusal lists every new answer, grouped by the item, not by its title."""
    tr, c, *_ = env
    text = "# Pier\n\n```choice Paint the pier?\n1. Blue\n2. Red\n```\n\n```choice Paint the pier?\n1. Now\n2. Later\n```\n"
    nid = _new(tr, text)
    tr.call("notes", {"id": nid})
    first, second = (i["id"] for i in _items(c, nid))
    _answer(c, nid, first, 1)
    _answer(c, nid, second, 0)
    with pytest.raises(mcp.ApiError) as refused:
        tr.call("note_write", {"id": nid, "text": text + "\nMore.\n", "kind": "review", "base": 1})
    said = str(refused.value)
    assert "«Paint the pier?» → 2. Red" in said and "«Paint the pier?» → 1. Now" in said


def test_a_mark_waits_for_a_version_being_written_and_keeps_the_version_it_was_made_on(env, monkeypatch) -> None:
    """R1 case 2: the operator answers on v1 while an agent writes v2, which
    changes that question. The answer waits for the write (one lock), is kept
    as made on v1, and is not put on the changed question."""
    import threading
    import time as _time
    tr, c, *_ = env
    nid = _new(tr)
    lamp = _id(_items(c, nid), "Lamp colour")
    tr.call("notes", {"id": nid})
    order: list[str] = []
    real = N._refuse_unread
    t: list[threading.Thread] = []

    def during(store, row, who):  # inside the write's lock, after its check
        real(store, row, who)
        # The page shows v1: it sends the version with the answer.
        t.append(threading.Thread(target=lambda: (_answer(c, nid, lamp, 1, version=1), order.append("mark"))))
        t[0].start()
        _time.sleep(0.5)  # without the lock the mark lands here
        order.append("write")

    monkeypatch.setattr(N, "_refuse_unread", during)
    v2 = V1.replace("Lamp colour at the pier head?", "Lamp colour at the harbour mouth?")
    assert tr.call("note_write", {"id": nid, "text": v2, "kind": "review", "base": 1})["version"] == 2
    t[0].join(10)
    assert order == ["write", "mark"]
    rows = [r for r in N.mark_rows(c.app.state.store, {nid})[nid] if r["kind"] == "answer"]
    assert [(r["item"], r["version"]) for r in rows] == [(lamp, "1")]
    back = tr.call("notes", {"id": nid})
    assert _answers(tr, nid)["Lamp colour at the harbour mouth?"] is None
    assert [(e["question"], e["answer"]["option"], e["version"]) for e in back["earlier"]] == [
        ("Lamp colour at the pier head?", "Red", 1)]


def test_a_mark_on_an_earlier_version_the_page_still_shows_is_kept(env) -> None:
    """The page sends the version it shows: an answer on v1 after v2 is
    written is recorded on v1 and placed by the rule, never refused."""
    tr, c, *_ = env
    nid = _new(tr)
    lamp = _id(_items(c, nid), "Lamp colour")
    _next(tr, nid, V1.replace("before the winter season", "before the spring"))
    r = c.post(f"/api/notes/{nid}/marks", json={"item": lamp, "kind": "answer", "value": 2, "version": 1})
    assert r.status_code == 200, r.text
    assert _answers(tr, nid)["Lamp colour at the pier head?"] == {"number": 3, "option": "White"}
    _next(tr, nid, V1.replace("```choice Lamp", "```choice 1. Lamp"))
    c.post(f"/api/notes/{nid}/marks", json={"item": lamp, "kind": "answer", "value": 0, "version": 2})
    earlier = tr.call("notes", {"id": nid})["earlier"]
    assert [(e["question"], e["answer"]["option"], e["version"]) for e in earlier] == [
        ("Lamp colour at the pier head?", "Green", 2)]
    assert c.post(f"/api/notes/{nid}/marks", json={"item": lamp, "kind": "answer", "value": 0, "version": 9}).status_code == 422


def test_only_a_chat_through_the_mcp_gate_marks_a_read(env) -> None:
    """R1 case 5: the read that lets a version through is a chat's own,
    through the MCP gate. Every way into N._SEEN, tried without it."""
    tr, c, root, *_ = env
    nid = _new(tr)
    _answer(c, nid, _id(_items(c, nid), "Lamp colour"), 0)
    store = c.app.state.store
    before = dict(N._SEEN)
    # A plain read names no chat it could trust.
    assert c.get(f"/api/notes/{nid}/agent?agent=cc-notes001").status_code == 200
    assert "seen" in c.get(f"/api/notes/{nid}/agent").json()
    # The read and the write routes with an agent's id but not through MCP: the gate refuses.
    for path, body in [(f"/api/notes/{nid}/read", {"agent_id": "cc-notes001", "seen": [9, 9]}),
                       ("/api/notes/write", {"agent_id": "cc-notes001", "id": nid, "text": V1, "kind": "review"})]:
        r = c.post(path, json=body)
        assert r.status_code == AGENT_REFUSED and "MCP" in r.text, r.text
    # No identity at all: refused by the route.
    assert c.post(f"/api/notes/{nid}/read", json={"seen": [9, 9]}).status_code == 422
    assert N._SEEN == before
    with pytest.raises(N.NoteRefused):
        N.mark_read(store, nid, {"agent_id": "cc-notes001", "seen": [True, 0]})
    # Through the tool: the read counts, as far as the ledgers go.
    tr.call("notes", {"id": nid})
    assert N._SEEN[(str(root), nid, "cc-notes001")] == (1, 0)


def test_answers_only_reads_no_text(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    items = _items(c, nid)
    _answer(c, nid, _id(items, "Keep the fog horn"), 1)
    _tick(c, nid, _id(items, "Check the batteries"), True)
    c.post(f"/api/notes/{nid}/comments", json={"text": "good list"})
    got = tr.call("notes", {"id": nid, "answers": True})
    assert set(got) == {"id", "title", "version", "operator", "earlier", "comments"}
    assert got["operator"] == [
        {"question": "Keep the fog horn on a timer?", "section": "Lamps", "options": ["Yes, every two minutes", "No, by hand"],
         "answer": {"number": 2, "option": "No, by hand"}},
        {"item": "Check the batteries", "section": "Steps", "ticked": True}]
    assert [x["text"] for x in got["comments"]] == ["good list"]
    assert "Harbour" not in str(got["operator"]) and "body" not in got


def test_a_taken_back_answer_on_a_carried_question_stays_taken_back(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    _answer(c, nid, _id(_items(c, nid), "Lamp colour"), 1)
    _next(tr, nid, V1.replace("```choice Lamp", "```choice 1. Lamp"))
    now = _id(_items(c, nid), "1. Lamp")
    _answer(c, nid, now, "")
    assert now not in c.get("/api/notes/feed").json()["marks"]["answers"]
    _answer(c, nid, now, 2)
    assert c.get("/api/notes/feed").json()["marks"]["answers"][now] == 2


def test_a_tick_stays_listed_when_a_later_version_writes_the_line_done_and_then_drops_it(env) -> None:
    tr, c, *_ = env
    nid = _new(tr)
    _tick(c, nid, _id(_items(c, nid), "Check the batteries"), True)
    _next(tr, nid, V1.replace("- [ ] Check the batteries", "- [x] Check the batteries"))
    out = _next(tr, nid, V1.replace("- [ ] Check the batteries\n", ""))
    assert [(o["item"], o["ticked"]) for o in out["orphaned"]] == [("Check the batteries", True)]
    assert [(e["text"], e["version"]) for e in c.get("/api/notes/feed").json()["marks"]["earlier"]] == [
        ("Check the batteries", 2)]


GATE = "## {s}\n\n```choice {n}Open the gate at night?\n1. Yes\n2. No\n```\n\n"


def _gates(order: list[str], numbered: bool) -> str:
    return "# Gates\n\n" + "".join(GATE.format(s=sec, n=f"{i}. " if numbered else "") for i, sec in enumerate(order, 1))


def _by_section(tr, nid: str) -> dict[str, str | None]:
    return {x["section"]: (x["answer"] or {}).get("option") for x in tr.call("notes", {"id": nid})["operator"]
            if "question" in x}


def test_an_id_proves_nothing_alike_questions_whose_sections_swap(env) -> None:
    """The data critic's R2: «1. Open…» in North, «2. Open…» in South; v2
    swaps the sections and numbers by position, so each id lands on the
    other gate. Neither answer goes onto the other gate: both show as
    answers to v1, once each."""
    tr, c, *_ = env
    nid = _new(tr, _gates(["North", "South"], numbered=True))
    north, south = (i["id"] for i in _items(c, nid))
    _answer(c, nid, north, 0)
    _answer(c, nid, south, 1)
    c.post(f"/api/notes/{nid}/comments", json={"item": north, "section": "North", "text": "only in summer"})
    _next(tr, nid, _gates(["South", "North"], numbered=True))
    now = _items(c, nid)
    assert now[0]["id"] == north and now[0]["section"] == "South"  # the id moved to the other gate
    assert _by_section(tr, nid) == {"South": None, "North": None}
    assert sorted((e["section"], e["answer"]["option"], e["version"]) for e in tr.call("notes", {"id": nid})["earlier"]) == [
        ("North", "Yes", 1), ("South", "No", 1)]
    (comment,) = c.get("/api/notes/feed").json()["comments"]
    assert (comment["item"], comment["section"]) == (north, "North") and "item_was" not in comment
    # The earlier version, read as it was: its own acts on its own items.
    assert c.get(f"/api/notes/{nid}/full?v=1").json()["marks"]["answers"] == {north: 0, south: 1}
    # A new act on v2 by the id that was North's in v1 is on v2's South, and not shown on v1's North.
    _answer(c, nid, now[0]["id"], 0, version=2)
    assert c.get(f"/api/notes/{nid}/full?v=1").json()["marks"]["answers"] == {north: 0, south: 1}
    assert _by_section(tr, nid) == {"South": "Yes", "North": None}


def test_three_alike_questions_rotated_through_three_sections(env) -> None:
    """Each section keeps its own question, written as before; the sections rotate."""
    tr, c, *_ = env
    gate = "## {s}\n\n```choice {n}. Open the gate at night?\n1. Yes\n2. No\n```\n\n"
    num = {"North": 1, "South": 2, "West": 3}
    text = lambda order: "# Gates\n\n" + "".join(gate.format(s=x, n=num[x]) for x in order)  # noqa: E731
    nid = _new(tr, text(["North", "South", "West"]))
    for item, value in zip((i["id"] for i in _items(c, nid)), (0, 1, 0)):
        _answer(c, nid, item, value)
    _next(tr, nid, text(["West", "North", "South"]))
    assert _by_section(tr, nid) == {"West": "Yes", "North": "Yes", "South": "No"}


def test_a_removed_section_with_a_question_alike_elsewhere_is_not_guessed(env) -> None:
    tr, c, *_ = env
    nid = _new(tr, _gates(["North", "South", "West"], numbered=True))
    items = _items(c, nid)
    _answer(c, nid, items[1]["id"], 1)  # South: No
    out = _next(tr, nid, _gates(["North", "West"], numbered=True))
    assert [(o["section"], o["answer"]["option"]) for o in out["orphaned"]] == [("South", "No")]
    assert _by_section(tr, nid) == {"North": None, "West": None}


def test_a_renamed_section_or_a_moved_question_keeps_its_answer_on_the_earlier_version(env) -> None:
    """The strict cut (the data critic's R4): a renamed section, or a question
    moved to another section that stays, is not provably the same question.
    The answer is not put on it; it shows in the history, once."""
    tr, c, *_ = env
    nid = _new(tr, "# Gate\n\n" + GATE.format(s="Questions", n=""))
    _answer(c, nid, _items(c, nid)[0]["id"], 1)
    out = _next(tr, nid, "# Gate\n\n" + GATE.format(s="Questions 1–3: the gate", n="1. "))
    assert [(o["section"], o["answer"]["option"]) for o in out["orphaned"]] == [("Questions", "No")]
    assert _by_section(tr, nid) == {"Questions 1–3: the gate": None}
    # North keeps «Inspect north», South «Inspect south»; the question moves from North to South.
    v1 = ("# Gates\n\n## North\n\n- [ ] Inspect north\n\n```choice Open the gate at night?\n1. Yes\n2. No\n```\n\n"
          "## South\n\n- [ ] Inspect south\n")
    v2 = ("# Gates\n\n## North\n\n- [ ] Inspect north\n\n## South\n\n- [ ] Inspect south\n\n"
          "```choice Open the gate at night?\n1. Yes\n2. No\n```\n")
    nid = _new(tr, v1)
    _answer(c, nid, next(i["id"] for i in _items(c, nid) if i["type"] == "choice"), 0)
    out = _next(tr, nid, v2)
    assert [(o["section"], o["answer"]["option"]) for o in out["orphaned"]] == [("North", "Yes")]
    assert _by_section(tr, nid) == {"South": None}


def test_two_alike_checklist_lines_in_one_section_are_not_guessed(env) -> None:
    tr, c, *_ = env
    text = "# Steps\n\n## Before\n\n- [ ] {a}Check the lamp\n- [ ] {b}check the lamp.\n"
    nid = _new(tr, text.format(a="", b=""))
    _tick(c, nid, _items(c, nid)[0]["id"], True)
    out = _next(tr, nid, text.format(a="1. ", b="2. "))
    assert [(o["item"], o["ticked"]) for o in out["orphaned"]] == [("Check the lamp", True)]


def test_a_refusal_places_each_act_by_the_chain_and_names_its_section(env) -> None:
    """_unread_acts by the same rule: an act on v1 whose id is another gate's in v2."""
    tr, c, *_ = env
    nid = _new(tr, _gates(["North", "South"], numbered=True))
    north, _south = (i["id"] for i in _items(c, nid))
    tr.call("notes", {"id": nid})
    _next(tr, nid, _gates(["South", "North"], numbered=True))
    _answer(c, nid, north, 0, version=1)  # the page still shows v1: North, Yes
    with pytest.raises(mcp.ApiError) as refused:
        tr.call("note_write", {"id": nid, "text": "# Gates\n\nNo gates.\n", "kind": "review"})
    said = str(refused.value)
    assert "«1. Open the gate at night?» (in «North» · an answer to v1, not carried to this one) → 1. Yes" in said, said


def test_a_refusal_says_what_the_page_shows_for_an_answer_through_reordered_options(env) -> None:
    """The data critic's R2 addendum: v1 Lamp (Green, Red, White), v2 reorders
    to (Red, Green, White), v3 rewrites the question. From the page still on
    v1 the operator picks 2. Red. The refusal names Red, as notes.earlier
    and the page do — not 2. Green, the v1 index read in v2."""
    tr, c, *_ = env
    lamp = "## Lamps\n\n```choice Lamp colour at the pier {w}?\n1. {a}\n2. {b}\n3. White\n```\n"
    nid = _new(tr, "# Pier\n\n" + lamp.format(w="head", a="Green", b="Red"))
    first = _items(c, nid)[0]["id"]
    _next(tr, nid, "# Pier\n\n" + lamp.format(w="head", a="Red", b="Green"))
    _next(tr, nid, "# Pier\n\n" + lamp.format(w="end", a="Red", b="Green"))
    _answer(c, nid, first, 1, version=1)
    (shown,) = c.get("/api/notes/feed").json()["marks"]["earlier"]
    assert (shown["version"], shown["answer"]) == (2, {"number": 1, "option": "Red"})
    with pytest.raises(mcp.ApiError) as refused:
        tr.call("note_write", {"id": nid, "text": "# Pier\n\nNo lamps.\n", "kind": "review"})
    said = str(refused.value)
    assert "«Lamp colour at the pier head?» (in «Lamps» · an answer to v2, not carried to this one) → 1. Red" in said, said
    assert "Green" not in said


def test_an_earlier_version_reads_the_acts_made_on_it_not_later_ones(env) -> None:
    """The UI critic's R2 case 3: on v1 North and a tick; on v2 (same question
    and line) South and the tick taken off. /full?v=1 shows North and the tick."""
    tr, c, *_ = env
    text = "# Ferry\n\n## Ask\n\n```choice Which pier?\n1. North\n2. South\n```\n\n- [ ] Ring the bell\n"
    nid = _new(tr, text)
    q, k = (i["id"] for i in _items(c, nid))
    _answer(c, nid, q, 0)
    _tick(c, nid, k, True)
    _next(tr, nid, text + "\nOne more line.\n")
    c.post(f"/api/notes/{nid}/marks", json={"item": q, "kind": "answer", "value": 1, "version": 2})
    c.post(f"/api/notes/{nid}/marks", json={"item": k, "kind": "tick", "value": False, "version": 2})
    old = c.get(f"/api/notes/{nid}/full?v=1").json()["marks"]
    assert (old["answers"], old["ticks"]) == ({q: 0}, {k: True})
    now = c.get(f"/api/notes/{nid}/full").json()["marks"]
    assert (now["answers"], now["ticks"]) == ({q: 1}, {k: False})


def test_an_earlier_version_shows_a_comment_under_its_own_question(env) -> None:
    """The UI critic's R2 case 2: a comment on v1's question; v2 renames and
    moves it. /full?v=1 has the comment on v1's id, /full on the current."""
    tr, c, *_ = env
    v1 = "# Ferry\n\n## Ask\n\n```choice May the ferry leave early?\n1. Yes\n2. No\n```\n"
    nid = _new(tr, v1)
    q1 = _items(c, nid)[0]["id"]
    c.post(f"/api/notes/{nid}/comments", json={"item": q1, "section": "Ask", "text": "only in summer"})
    _next(tr, nid, "# Ferry\n\n## Later\n\n```choice May the ferry leave late?\n1. Yes\n2. No\n```\n")
    (old,) = c.get(f"/api/notes/{nid}/full?v=1").json()["comments"]
    assert (old["item"], old["section"]) == (q1, "Ask")
    (cur,) = c.get(f"/api/notes/{nid}/full").json()["comments"]
    assert cur["item"] == q1 and "item_was" not in cur  # not carried: left among the earlier comments


def test_a_version_with_two_alike_questions_or_lines_is_refused_naming_both(env) -> None:
    """R4: the operator could not answer them apart (one id on the page)."""
    tr, c, *_ = env
    with pytest.raises(mcp.ApiError) as refused:
        tr.call("note_write", {"text": _gates(["North", "South"], numbered=False), "kind": "review"})
    said = str(refused.value)
    assert "two questions read the same: «Open the gate at night?» in «North» and «South»" in said
    assert "Nothing was written" in said
    lines = "# Ramp\n\n## North\n\n- [ ] Test the ramp lever\n\n## South\n\n- [ ] Test the ramp lever\n"
    with pytest.raises(mcp.ApiError, match="two checklist lines read the same"):
        tr.call("note_write", {"text": lines, "kind": "actions"})
    nid = _new(tr, _gates(["North", "South"], numbered=True))
    with pytest.raises(mcp.ApiError, match="two questions read the same"):
        _next(tr, nid, _gates(["North", "South"], numbered=False))
    assert c.get(f"/api/notes/{nid}/full").json()["versions"] == 1


def _write_version_directly(c, nid: str, text: str) -> None:
    """A version as notes written before R4 may hold (note_write refuses it now):
    the version file and its ledger row, as the server writes them."""
    from backend.csvio import append_row
    from backend.entities import NOTE_VERSION_COLUMNS
    root = c.app.state.store.data_root
    n = len(N.versions_of(c.app.state.store, nid)) + 1
    rel = f"note_details/{nid}/v{n:03d}-old.md"
    (root / rel).write_text(text, encoding="utf-8")
    append_row(root / N.VERSIONS_FILE, NOTE_VERSION_COLUMNS, {
        "id": f"{nid}#{n}", "note_id": nid, "n": str(n), "at": f"2026-12-15T23:0{n}:00", "agent_id": "cc-notes001",
        "title": "Gates", "kind": "review", "words": "9", "file": rel})


def test_two_items_of_one_id_in_an_old_version_take_no_answer_and_lose_none(env) -> None:
    """The data critic's R3 case and the UI critic's: a version written before
    the refusal existed holds the same question in North and South — one id
    for two questions. An answer given on it cannot be told to one of them:
    it shows in the history, once, and on neither question."""
    tr, c, *_ = env
    nid = _new(tr, _gates(["North", "South"], numbered=True))
    _write_version_directly(c, nid, _gates(["North", "South"], numbered=False))
    alike = _items(c, nid)[0]["id"]
    _answer(c, nid, alike, 0, version=2)
    back = tr.call("notes", {"id": nid})
    assert all(x["answer"] is None for x in back["operator"] if "question" in x)
    assert [(e["section"], e["answer"]["option"], e["version"]) for e in back["earlier"]] == [("North", "Yes", 2)]
    # The checklist line, ticked on such a version: no tick shown twice, one in the history.
    lines = "# Ramp\n\n## North\n\n- [ ] {n}Test the ramp lever\n\n## South\n\n- [ ] {s}Test the ramp lever\n"
    nid = _new(tr, lines.format(n="1. ", s="2. "))
    _write_version_directly(c, nid, lines.format(n="", s=""))
    lever = _items(c, nid)[0]["id"]
    _tick(c, nid, lever, True)
    feed = c.get("/api/notes/feed").json()["marks"]
    assert lever not in feed["ticks"]
    assert [(e["section"], e["text"], e["value"]) for e in feed["earlier"] if e["note_id"] == nid] == [
        ("North", "Test the ramp lever", True)]


@pytest.mark.parametrize(("a", "b"), [("A. Gate", "B. Gate"), ("1. Gate", "2. Gate")])
def test_two_sections_that_differ_by_their_prefix_are_two_sections(env, a: str, b: str) -> None:
    """The data critic's R5: both sections stay; the question moves from
    the first to the second. Sections are compared as written."""
    tr, c, *_ = env
    v1 = (f"# Gates\n\n## {a}\n\n- [ ] Inspect left\n\n```choice Open the gate at night?\n1. Yes\n2. No\n```\n\n"
          f"## {b}\n\n- [ ] Inspect right\n")
    v2 = (f"# Gates\n\n## {a}\n\n- [ ] Inspect left\n\n## {b}\n\n- [ ] Inspect right\n\n"
          "```choice Open the gate at night?\n1. Yes\n2. No\n```\n")
    nid = _new(tr, v1)
    _answer(c, nid, next(i["id"] for i in _items(c, nid) if i["type"] == "choice"), 0)
    out = _next(tr, nid, v2)
    assert [(o["section"], o["answer"]["option"]) for o in out["orphaned"]] == [(a, "Yes")]
    assert _by_section(tr, nid) == {b: None}


@pytest.mark.parametrize("v2", ["1. Open the gate at night?", "open the gate at night?", "Open the gate at night",
                                "**Open the gate at night?**"])
def test_a_question_written_otherwise_is_another_question(env, v2: str) -> None:
    """As written: a number, case, the closing mark or markup make another text."""
    tr, c, *_ = env
    text = "# Gate\n\n## Gate\n\n```choice {q}\n1. Yes\n2. No\n```\n"
    nid = _new(tr, text.format(q="Open the gate at night?"))
    _answer(c, nid, _items(c, nid)[0]["id"], 0)
    out = _next(tr, nid, text.format(q=v2))
    assert [o["answer"]["option"] for o in out["orphaned"]] == ["Yes"]


@pytest.mark.parametrize(("q1", "o1", "q2", "o2"), [
    ("Route?", ["A|B", "C"], "Route?", ["A", "B|C"]),
    ("Project", ["AB", "C"], "ProjectA", ["B", "C"]),
])
def test_a_comment_left_on_an_earlier_version_is_never_drawn_under_a_new_question_of_its_id(
        env, q1: str, o1: list[str], q2: str, o2: list[str]) -> None:
    """The data critic's R6: two other questions in one section that join to
    the same text, so to the same id. The answer goes to the history; the
    comment is marked as standing on v1, and the page lists it only among
    the comments from earlier versions, not under the new question."""
    tr, c, *_ = env
    text = "# Routes\n\n## North\n\n```choice {q}\n" + "{opts}```\n"
    opts = lambda o: "".join(f"{i}. {x}\n" for i, x in enumerate(o, 1))  # noqa: E731
    nid = _new(tr, text.format(q=q1, opts=opts(o1)))
    first = _items(c, nid)[0]["id"]
    _answer(c, nid, first, 0)
    assert c.post(f"/api/notes/{nid}/comments", json={"item": first, "section": "North", "text": "only for the first"}).status_code == 200
    out = _next(tr, nid, text.format(q=q2, opts=opts(o2)))
    assert _items(c, nid)[0]["id"] == first  # the same id for another question
    assert [o["answer"]["option"] for o in out["orphaned"]] == [o1[0]]
    (comment,) = c.get("/api/notes/feed").json()["comments"]
    assert (comment["item"], comment["section"], comment["earlier_version"]) == (first, "North", 1)
    # v1 read as it was: the comment is under its own question there.
    (old,) = c.get(f"/api/notes/{nid}/full?v=1").json()["comments"]
    assert "earlier_version" not in old and old["item"] == first
