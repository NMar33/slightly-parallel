"""The label a cluster of near-duplicate sends is known by (tk_2a07f911).

The prompt library's page keeps a dismissed candidate out of view by its
cluster label. The label was the cluster's smallest member key
(«project|agent|session|turn»): a new send whose key sorted lower — another
project, a new session's hash — renamed the cluster, and the dismissed
candidate came back. The label is now the print of the cluster's earliest
member: a new send is always later, whatever its key or its words. Two
clusters that merge take the earlier one's label; the later one's label is
still a member's print, so a page keeps the merged candidate dismissed when
either was.
"""

from __future__ import annotations

from pathlib import Path

from backend import promptlib
from backend.db import ViewStore
from backend.sessions import cluster_labels, fingerprint

from tests.conftest import make_chat

BODY = (
    "Write a short press release about what we shipped. Under 200 words. "
    "No marketing language, no adjectives doing work a fact could do. "
    "Lead with the thing that changed for the reader, then the mechanism, "
    "then one number that is actually true. End on what it does not do yet."
)
OTHER = (
    "Read the open issues of the board and say which three block a release, "
    "with the reason for each in one line, the files they touch and who "
    "last worked on them, then propose the order to take them in tomorrow."
)


def _labels(root: Path) -> dict[tuple[str, str, int], str]:
    store = ViewStore(data_root=root)
    store.rebuild()
    return {(str(r["project"]), str(r["session_id"]), int(r["turn"])): str(r["cluster"])
            for r in store.query("SELECT project, session_id, turn, cluster FROM turn_prints")}


def _send_four(root: Path, project: str, agent: str, day: int, body: str = BODY) -> None:
    make_chat(root, project, agent, [
        (f"2026-09-{day:02d}T10:00:00", f"First, the plan. {body}", "ok"),
        (f"2026-09-{day + 1:02d}T10:00:00", f"Second, again. {body}", "ok"),
        (f"2026-09-{day + 2:02d}T10:00:00", f"Third time now. {body}", "ok"),
        (f"2026-09-{day + 3:02d}T10:00:00", f"Fourth go. {body}", "ok"),
    ])


def test_a_later_send_with_a_lower_key_does_not_rename_the_cluster(data_root: Path):
    _send_four(data_root, "ZULU", "zulu-lead-2609-01", 1)
    before = set(_labels(data_root).values()) - {""}
    assert len(before) == 1
    # A later send of the same prompt from a project whose key sorts first.
    make_chat(data_root, "AAAA", "aaaa-lead-2609-02", [("2026-09-20T10:00:00", f"Once more. {BODY}", "ok")])
    after = _labels(data_root)
    assert {v for k, v in after.items() if k[0] == "AAAA"} == before, "the new send joined under the old label"
    assert set(after.values()) - {""} == before


def test_two_builds_and_a_restart_of_the_same_files_give_the_same_labels(data_root: Path):
    _send_four(data_root, "ALPHA", "alpha-lead-2609-01", 1)
    _send_four(data_root, "BETA", "beta-lead-2609-01", 5, OTHER)
    store = ViewStore(data_root=data_root)
    store.rebuild()
    first = sorted(str(r["cluster"]) for r in store.query("SELECT cluster FROM turn_prints"))
    store.rebuild()                                  # the same store again
    again = sorted(str(r["cluster"]) for r in store.query("SELECT cluster FROM turn_prints"))
    restarted = sorted(_labels(data_root).values())  # a new store: a restart
    assert first == again == restarted


def test_a_dismissed_candidate_keeps_its_label_across_a_rebuild_with_new_sends(data_root: Path):
    _send_four(data_root, "ZULU", "zulu-lead-2609-01", 1)
    store = ViewStore(data_root=data_root)
    store.rebuild()
    (offered,) = promptlib.candidates(store)
    dismissed = offered["cluster"]
    make_chat(data_root, "AAAA", "aaaa-lead-2609-02", [("2026-09-20T10:00:00", f"Once more. {BODY}", "ok")])
    store = ViewStore(data_root=data_root)           # restart
    store.rebuild()
    (again,) = promptlib.candidates(store)
    assert again["cluster"] == dismissed and again["sends"] == 5


def test_two_clusters_that_merge_take_the_earlier_label_and_keep_the_later_one_among_their_prints():
    """Unit: the earlier cluster's first member names the merged one; the
    later cluster's old label is still one of its members' prints."""
    early = {"key": "ZZ|a|s1|1", "print": fingerprint("early words"), "at": "2026-09-01T10:00:00"}
    late = {"key": "AA|b|s2|1", "print": fingerprint("late words"), "at": "2026-09-05T10:00:00"}
    later_send = {"key": "AA|b|s2|2", "print": fingerprint("late words again"), "at": "2026-09-06T10:00:00"}
    prints = [early, late, later_send]
    apart = cluster_labels({early["key"]: early["key"], late["key"]: late["key"],
                            later_send["key"]: late["key"]}, prints)
    assert apart[late["key"]] == late["print"] and apart[early["key"]] == early["print"]
    # A send bridges them: one cluster now.
    merged = cluster_labels({p["key"]: "AA|b|s2|1" for p in prints}, prints)
    assert set(merged.values()) == {early["print"]}, "the earlier cluster's label wins"
    assert apart[late["key"]] in {p["print"] for p in prints}, "the losing label stays a member's print"


def test_a_candidate_lists_every_members_print(data_root: Path):
    _send_four(data_root, "ALPHA", "alpha-lead-2609-01", 1)
    store = ViewStore(data_root=data_root)
    store.rebuild()
    (offered,) = promptlib.candidates(store)
    prints = {str(r["print"]) for r in store.query("SELECT print FROM turn_prints WHERE cluster = ?",
                                                   (offered["cluster"],))}
    assert set(offered["prints"]) == prints and offered["cluster"] in prints
