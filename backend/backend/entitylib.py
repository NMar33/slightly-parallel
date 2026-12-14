"""Creating one entry of any lens: the gate an agent meets, what each lens
prepares before the write, the advisory checks of its level contract, the
id minted from its content and the detail document beside the row.

The lens routes (routers/lenses.py) and the libraries that create on a
router's behalf (timeauto, the task gate) all call create_entity; it lives
outside the routers so a library imports none."""

from __future__ import annotations

import hashlib
import os
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from . import entry_fields, frontmatter, mcp_args, writekeys
from .actors import identity_of, refuse_agent, written_by_agent
from .answers import create_answer
from .chatstore import PROJECT_CODE_RE
from .csvio import append_if_absent, lock_path, read_rows
from .db import TaskAppend, ViewStore
from .docs_md import build_detail, parse_sections, read_detail, resolve_under, safe_ref_part
from .entities import Entity
from .file_entries import assessment_summary, prepare_file_entry
from .file_safety import acquire_flock, atomic_write
from .refusals import Reasons
from .vocab import HEADLINE_REQUIRED, enum_problems

# Writes that are the operator's alone. Sprints are planned by a person.
OPERATOR_ONLY: dict[str, str] = {
    # A publish card is the operator's own #publish message (what shipped,
    # worth telling); the page and its documents are the operator's.
    "publish": ("a publish card starts from the operator's own #publish message, kept by the server; "
                "the agent writes its text, context and attachments with MCP publish_write"),
    # A rule is the operator's own #rule message, kept by the server. An
    # agent's rule was accepted with a warning, made active, and served to
    # every agent of the project as the operator's (sp://rules).
    "rule": (
        "a rule is the operator's own #rule message, kept by the server — write "
        "its interpretation with the MCP tool interpret {lens: \"rule\", id, text}"
    ),
    "sprint": "sprints are the operator's — an agent does not start, end or change one",
    "time_entry": "time entries are the operator's timer — an agent does not start, stop or change one",
    "prompt_run": "a prompt's rating is the operator's — an agent does not write one",
    # The operator's prompt is already captured verbatim in the chat log.
    # An agent writing a second copy of it can only disagree with the first,
    # so the library harvests #prompt instead — see promptlib.py.
    "prompt": (
        "prompts are harvested, not reported — tag the message #prompt and "
        "the library takes it from the chat log verbatim"
    ),
    "skill": (
        "skills come from #skill in a message or the Skills page — an agent "
        "writes a draft with the MCP tool skill_draft"
    ),
    "artifact": (
        "artifacts come from #artifact in a message or the Artifacts page — an "
        "agent writes the folder and makes the record with the MCP tool "
        "artifact_write"
    ),
    "note": (
        "a note is written with the MCP tool note_write {title, kind, text, "
        "task_id?, entrypoint_id?} — versions, pictures and the operator's marks come with it"
    ),
}


# Lenses an agent changes but never makes: the row is kept from the
# operator's message. Said in the schema too, so the translator's lens list
# and the server's answer are one text.
AGENT_CREATE_REFUSED: dict[str, str] = {
    "entrypoint": (
        "an entry point is kept from the operator's #entrypoint message, not written by an agent — "
        "offer one with the MCP tool entrypoint_offer; inside a topic, add a stop (entrypoint_stop) "
        "or a way in (entrypoint_way)"),
}


def refuse_agent_write(ent: Entity, body: dict) -> None:
    reason = OPERATOR_ONLY.get(ent.name)
    if reason and written_by_agent(body):
        refuse_agent(reason)


def _pre_create_file(store: ViewStore, body: dict) -> None:
    # Per-project chain + paths normalisation + git fill (file_entries.py).
    prepare_file_entry(store, body)


# Architecture creation is bespoke: routers/architecture.py registers its
# own POST /api/architecture (the per-scan form) ahead of this router, so
# the generic create below never sees it. List/detail stay generic.


def _pre_create_task(_store: ViewStore, body: dict) -> None:
    from . import taskreview

    body.pop("review_outbox", None)  # Only Send back records a pending operator message.
    body["projects"] = task_membership(str(body.get("project") or ""), body.get("projects"))
    body.setdefault("status", "unclassified")
    if not body.get("status"):
        body["status"] = "unclassified"
    if not body.get("position"):
        body["position"] = "0"
    raw_prio = body.get("priority")
    if isinstance(raw_prio, str) and raw_prio.strip().lower() in taskreview.PRIORITY_INPUT_MAP:
        body["priority"] = taskreview.PRIORITY_INPUT_MAP[raw_prio.strip().lower()]
    elif raw_prio in (None, "") and str(body.get("status") or "").strip().lower() == "agent":
        body["priority"] = "p2"
    raw_origin = body.get("origin")
    if raw_origin in (None, ""):
        body["origin"] = "agent" if written_by_agent(body) else "human"


def task_membership(home: str, raw: Any) -> str:
    """Comma-separated membership list, home first, no duplicates or blanks."""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = str(raw or "").split(",")
    seen: list[str] = []
    for code in [home, *items]:
        c = code.strip()
        if c and c not in seen:
            seen.append(c)
    return ",".join(seen)


def project_codes(value: Any) -> list[str]:
    """The codes a comma-separated project list names, in order, once each.

    The one reading of a task's ``projects`` (and of an agent's, tk_d1d25a4d):
    spaces anywhere are dropped, blanks skipped, case kept. A list is read
    as its items joined. The SQL twin is ``project_codes_sql``; the
    TypeScript one frontend/src/lib/projectCodes.ts. One table holds all
    three to the same answers (testdata/project_codes/table.json)."""
    if isinstance(value, (list, tuple)):
        value = ",".join(str(x) for x in value)
    out: list[str] = []
    for part in str(value or "").replace(" ", "").split(","):
        if part and part not in out:
            out.append(part)
    return out


def project_lists(value: Any, code: str) -> bool:
    """Whether the project list ``value`` names ``code``, as a whole code:
    ``seo`` never reads ``seo-fight``."""
    return bool(code) and code in project_codes(value)


def project_codes_sql(column: str) -> str:
    """SQL that is true when ``column`` lists the code bound to its one
    ``?``, read as ``project_codes`` reads it. Bind ``project_code_param``.

    ``instr`` and not ``LIKE``: LIKE reads ``_`` and ``%`` in a code as
    wildcards (``a_b`` matched ``axb``)."""
    return f"instr(',' || REPLACE(COALESCE(CAST({column} AS VARCHAR), ''), ' ', '') || ',', ?) > 0"


def project_code_param(code: str) -> str | None:
    """The value bound to ``project_codes_sql``: None (matches nothing) for
    a code no list can name — blank, or holding a comma or a space."""
    if not code or "," in code or " " in code:
        return None
    return f",{code},"


def _pre_create_decision(_store: ViewStore, body: dict) -> None:
    if body.get("rationale") in (None, "") and body.get("l2"):
        body["rationale"] = body["l2"]
    if body.get("alternatives_n") in (None, "") and isinstance(body.get("l3"), list):
        body["alternatives_n"] = len(body["l3"])


def _pre_create_snippet(_store: ViewStore, body: dict) -> None:
    if not body.get("position"):
        body["position"] = "100"


def _pre_create_time_entry(_store: ViewStore, body: dict) -> None:
    # Times typed by hand come naive: stored with their UTC offset, as the
    # timer's own are (clocktime.py, tk_3a363c87).
    from .timelib import stamp_offsets
    body.update(stamp_offsets(body))


PRE_CREATE: dict[str, Callable[[ViewStore, dict], None]] = {
    "decision": _pre_create_decision,
    "file": _pre_create_file,
    "task": _pre_create_task,
    "snippet": _pre_create_snippet,
    "time_entry": _pre_create_time_entry,
}


# ---------------------------------------------------------------------------
# Level-contract checks — advisory, never blocking
# ---------------------------------------------------------------------------
#
# Each lens defines what its L2/L3 layers owe the reader (the "level
# contract", mirrored in the frontend lens registry and the Guide page).
# Creates that fall short still persist, but the response carries a
# `warnings` list so a well-behaved agent can fix and re-post.


def _l2_of(body: dict) -> str:
    return str(body.get("l2") or "").lower()


def _warn_decision(body: dict) -> list[str]:
    warnings = []
    weight = str(body.get("weight") or "normal")
    if weight == "minor":
        return warnings  # a minor decision is one line and one reason
    if not body.get("l3"):
        warnings.append(
            "`alternatives` should list each option turned down "
            "('<option> — rejected: <specific reason>')."
        )
    if weight == "major" and not any(
        k in _l2_of(body)
        for k in ("revisit", "reversal", "revert", "undo", "reconsider", "re-evaluate")
    ):
        warnings.append(
            "`why` should say what would make us undo it — what "
            "observation would make us undo this decision."
        )
    return warnings


def _warn_problem(body: dict) -> list[str]:
    warnings = []
    if not any(
        k in _l2_of(body)
        for k in ("block", "impact", "affect", "prevent", "stall", "delay")
    ):
        warnings.append(
            "`impact` should say what this affects — what this "
            "problem blocks downstream — and who or what owns the fix."
        )
    if not body.get("l3"):
        warnings.append(
            "`attempts` should list what was already tried "
            "('<tried> — <result>') so the next agent does not repeat them."
        )
    return warnings


def _warn_file(body: dict) -> list[str]:
    warnings = []
    paths = body.get("paths") if isinstance(body.get("paths"), list) else []
    if not paths:
        warnings.append(
            "a file entry needs a paths list — one record per "
            "file you modified, with importance/blast_radius/why. Without it "
            "the heatmap has nothing to plot."
        )
    else:
        summary = assessment_summary(paths)
        if summary["judged"] == 0:
            warnings.append(
                "no path carries a judgment (importance, "
                "blast_radius, test_coverage, why). Git already knows what "
                "moved; the entry exists to say which moves matter."
            )
    if not body.get("trigger_id"):
        warnings.append(
            "set trigger_lens/trigger_id to the scan that "
            "prompted this entry so the chain is replayable."
        )
    return warnings


CONTRACT_CHECKS: dict[str, Callable[[dict], list[str]]] = {
    "decision": _warn_decision,
    "problem": _warn_problem,
    "file": _warn_file,
}


def mint_id(ent: Entity, body: dict, seed_extra: str = "") -> str:
    """Deterministic 8-hex id — identical payloads mint the identical id.

    ``seed_extra`` is text that is part of the payload but not a column
    (a task's description lives in its document): two posts that differ
    only there are two entries, not one silent fold.
    """
    fields = ent.id_fields or (
        "created_date", "created_time", "project", "agent_id", ent.headline_field,
    )
    key = "|".join(str(body.get(k, "")) for k in fields)
    if seed_extra:
        key += "|" + hashlib.sha256(seed_extra.encode("utf-8")).hexdigest()[:16]
    return ent.id_prefix + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def named_text(ent: Entity, row: dict, l2: Any, l3: Any, l4: Any) -> dict[str, Any]:
    """An entry's text by name, for every detail answer (entry_fields.py)."""
    head = row.get(ent.headline_field) or row.get("l1") or ""
    return entry_fields.from_slots(ent.name, head, l2, l3, l4, ent.columns)


def detail_ref(ent: Entity, row: dict, eid: str) -> str:
    """Where an entry's detail document lives, minted from its row.

    The path segments are folded to a safe charset — a request body must
    not be able to steer the write location. The id keeps the path unique:
    two same-minute creates (or entities without created_time, like
    sprints) must never share a detail doc. The two update paths minted
    theirs without the id; one rule now.
    """
    date_part = safe_ref_part(str(row.get("created_date", "")).replace("-", ""), "nodate")
    time_part = safe_ref_part(str(row.get("created_time", "")).replace(":", ""), "0000")
    slug = safe_ref_part(str(row.get("project") or "unknown").lower())
    agent_part = safe_ref_part(str(row.get("agent_id") or eid).lower())
    return f"{ent.detail_dir}/{date_part}-{time_part}__{slug}__{agent_part}__{eid}.md"


def doc_path(store: ViewStore, ent: Entity, row: dict, eid: str) -> tuple[str, Path]:
    """(md_ref, path) an entry's detail document is written to.

    The row's own ``md_ref`` when it stays inside the data root; otherwise
    (none yet, or a ``../`` or an absolute path someone put in the CSV) a
    fresh one minted from the row. Reads already went through
    ``resolve_under``; writes took the CSV's word.
    """
    ref = str(row.get("md_ref") or "")
    path = resolve_under(store.data_root, ref) if ref else None
    if path is None:
        ref = detail_ref(ent, row, eid)
        path = store.data_root / ref
    return ref, path


_SLOTS = frozenset({"l1", "l2", "l3", "l4"})

#: What the server owns in a row: compared by no repost (tk_103fef81).
SERVER_OWNED: frozenset[str] = frozenset({"id", "md_ref", "project"}) | mcp_args.STAMPED


#: Lenses whose text (l2/l3/l4) a same-id repost does not compare: the
#: answer is 200 existing whatever text it sends. A prompt's rating keeps no
#: md_ref in its row; its document is named by an id suffix and no read
#: shows it, so a repost is judged by its columns alone (tk_103fef81, round 3).
TEXT_NOT_COMPARED: frozenset[str] = frozenset({"prompt_run"})


def project_code(value: Any) -> str:
    """A project code as sent, made the code it names: trimmed, nothing
    else (no case folding). The one normalisation: what is checked is what
    is stored."""
    return str(value or "").strip()


def project_canonical(store: ViewStore, code: str) -> str | None:
    """The code of the project ``code`` names, as its folder is named, or
    None when there is none. The folder is looked up as the product always
    did (``projects/<code>`` is a folder), so a filesystem that folds case
    (macOS, Windows) finds ALPHA's folder for «alpha», and Linux does not.
    What is stored is then the folder's own name: «alpha» there is written
    as «ALPHA», never as a code no page lists (tk_103fef81)."""
    if not PROJECT_CODE_RE.match(code):
        return None
    root = store.data_root / "projects"
    if not (root / code).is_dir():
        return None
    try:
        names = os.listdir(root)
    except OSError:
        return code
    if code in names:
        return code
    folded = [n for n in names if n.casefold() == code.casefold()]
    return folded[0] if len(folded) == 1 else code


def project_exists(store: ViewStore, code: str) -> bool:
    """Whether ``code`` names a project of this data root (project_canonical).
    The one test: routers.deps ``known_project`` answers 404 with it."""
    return project_canonical(store, code) is not None


def project_problem(store: ViewStore, value: Any, lens: str = "") -> str | None:
    """Why a sent ``project`` is no project code, or None when it is one:
    a JSON string that names a project folder once trimmed."""
    if not isinstance(value, str):
        return "project must be a text code"
    code = project_code(value)
    if not code:
        return "project is empty: name a project, or leave project out"
    if not project_exists(store, code):
        return unknown_project_reason(code, lens)
    return None


def unknown_project_reason(code: str, lens: str = "") -> str:
    if code == "_all":
        # The old cross-project standups: still read, no longer written.
        return f"_all is not a project; write the {lens or 'entry'} to a project"
    return f"there is no project {code!r}: write to a project that exists"


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def repost_differs(store: ViewStore, ent: Entity, sent: set[str], body: dict,
                   existing: dict[str, Any]) -> list[str]:
    """The fields a repost of ``existing`` (same id) says otherwise.

    Only what the client sent is compared, and only when it sent a value:
    a retry that sends less is a repeat. What the server owns (who, when,
    the session, the id, the document's place) is not compared; nor is a
    value only the server fills (a file entry's git diff). A column is
    read back from the CSV as it was written; the text (l2/l3/l4) through
    the same document writer and reader the entry went through.
    """
    eid = str(existing.get("id") or "")
    stored = next((r for r in read_rows(store.data_root / ent.csv) if r.get("id") == eid), None)
    if stored is None:
        stored = {k: "" if v is None else str(v) for k, v in existing.items()}
    out: list[str] = []
    # The headline is part of most minted IDs. A standup's day is its ID,
    # so its headline has to be compared like the other CSV columns.
    detail_slots = _SLOTS - {"l1"} if ent.name == "standup" else _SLOTS
    for key in ent.columns:
        if key in sent and key not in SERVER_OWNED and key not in detail_slots and not _empty(body.get(key)):
            if str(body[key]) != str(stored.get(key) or ""):
                out.append(key)
    # The text is found as a read finds it: by the row's md_ref. A lens that
    # keeps none (a prompt's rating) has no text a read can show, and its
    # place is never made up from the repost's own stamps (critic-b, round 2):
    # its columns alone are compared.
    where = "" if ent.name in TEXT_NOT_COMPARED else str(stored.get("md_ref") or "")
    texts = ([s for s in ("l2", "l3", "l4") if s in sent and not _empty(body.get(s))]
             if where or ent.name == "standup" else [])
    if texts:
        mine = parse_sections(build_detail({s: body[s] for s in texts}, eid))
        theirs = read_detail(store.data_root, where)
        out += [s for s in texts if mine[("l2", "l3", "l4").index(s)] != theirs[("l2", "l3", "l4").index(s)]]
    return out


def _standup_identity(row: dict[str, Any]) -> tuple[str, str] | None:
    from .standuplib import covered_day

    project, day = project_code(row.get("project")), covered_day(row)
    return (project, day) if project and day else None


def _refuse_repost(ent: Entity, eid: str, differs: list[str]) -> None:
    # A slot is said by the name the writer sent it under: «why (l2)».
    names = {f.slot: f.name for f in reversed(entry_fields.fields_for(ent.name, ent.columns))}
    said = [f"{names[k]} ({k})" if k in names and names[k] != k else k for k in differs]
    why = Reasons()
    fix = ("use update_entry to change this day's standup" if ent.name == "standup" else
           "send the same text to repeat it, change the entry with update_entry, or write a new entry")
    why.add(f"{ent.name} {eid} is already written with another {', '.join(said)}; nothing was written",
            fix, status=409, code="differs")
    why.raise_if_any()


def entry_fingerprint(body: dict) -> str:
    return writekeys.digest({k: v for k, v in body.items()
                            if k not in (SERVER_OWNED - {"project"}) and k not in ("request_id", writekeys.AUTOMATIC)})


def create_entity(store: ViewStore, ent: Entity, body: dict, seed_extra: str = "",
                  strict: bool = False, *, fixed_id: str = "", request_payload: str = "") -> dict:
    """Persist one entity row + its MD detail document.

    Idempotent on the minted id: re-POSTing an identical payload returns the
    existing row instead of appending a duplicate; the answer then carries
    ``existing: true`` so a caller can say so.

    ``strict`` (the generic lens route, tk_103fef81): a project named must
    exist (422), and a repost of the same id must say the same (409,
    ``repost_differs``) — it was answered ``existing`` and the writer took
    its new text for written.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="send the body as a JSON object")
    request = writekeys.key(body, identity_of(body))
    resource = f"entity-{ent.name}"
    intent = writekeys.serialized(store.data_root, resource, request) if request else nullcontext()
    with intent:
        return _create_entity(store, ent, body, seed_extra, strict, fixed_id, request, request_payload, resource)


def _create_entity(store: ViewStore, ent: Entity, body: dict, seed_extra: str, strict: bool,
                   fixed_id: str, request: str, request_payload: str, resource: str) -> dict:
    payload = request_payload or (entry_fingerprint(body) if request else "")
    automatic = body.pop(writekeys.AUTOMATIC, False) is True
    body.pop("request_id", None)
    body.pop("write_request", None)
    refuse_agent_write(ent, body)
    if (reason := AGENT_CREATE_REFUSED.get(ent.name)) and written_by_agent(body):
        refuse_agent(reason)
    # Named with the first line's absence, in one answer (tk_90c1ba5f).
    why = Reasons()
    if written_by_agent(body):
        # Identity an agent sends is refused (tk_0b8a32d2), a lens's own
        # column included: a vision's session_id is the server's to fill, and
        # a forged one was stored. The writer is agent_id/actor, and the
        # translator stamps created_date/created_time on every create.
        stray = sorted(k for k in body if k in mcp_args.STAMPED and body[k] not in (None, "")
                       and k not in ("agent_id", "actor", "created_date", "created_time"))
        if stray:
            why.add(mcp_args.stamped_refusal(stray), code="stamped")
    # Agents write what the entry holds by name (entry_fields.py); the names
    # land in the storage slots here, before anything reads them.
    entry_fields.to_slots(ent.name, body, ent.columns)
    # L1 is the headline in the contract every agent writes to, but a few
    # entities name that column something of their own (decisions call it
    # decision_text, goals goal_text). Without this the row is created
    # headless and only fails much later, in a reader that requires it.
    head = ent.headline_field
    if head != "l1" and not str(body.get(head) or "").strip():
        if str(body.get("l1") or "").strip():
            body[head] = body["l1"]
        elif ent.name in HEADLINE_REQUIRED:
            named = entry_fields.fields_for(ent.name, ent.columns)
            first = named[0].name if named else head
            why.add(f"{ent.name} needs its first line: send {first}", code="empty", field=first)
    if strict and "project" in ent.columns and "project" in body:
        # A project, when sent, is a JSON string naming a project after
        # trimming; anything else is refused and nothing is written. Left
        # out, the create goes on as it always did (round 4).
        if (problem := project_problem(store, body["project"], ent.name)) is not None:
            why.add(problem, code="project", field="project")
        else:
            # The code checked is the code stored: row, document and id alike.
            body["project"] = project_canonical(store, project_code(body["project"]))
    why.raise_if_any()
    sent = set(body)    # what the client sent, before the server fills defaults
    pre = PRE_CREATE.get(ent.name)
    if pre:
        pre(store, body)
    # A column holds one text value. A list or an object was stored as its
    # Python text ("['a value']") in every lens (round 5, agent-shaped
    # writes); the task update refuses it the same way. After
    # PRE_CREATE, which reads a list where one is meant (a task's projects).
    # Every such column and every value outside its vocabulary, at once
    # (tk_90c1ba5f).
    for col in ent.columns:
        if col not in _SLOTS and isinstance(body.get(col), (list, dict)):
            why.add(f"{col} is text, not a list or an object", code="shape", field=col)
    for field, line in enum_problems(ent.name, body):
        if not any(r.field == field for r in why.items):
            why.add(line, code="vocabulary", field=field)
    why.raise_if_any()

    check = CONTRACT_CHECKS.get(ent.name)
    warnings = check(body) if check else []

    standup_key = _standup_identity(body) if ent.name == "standup" else None
    if request and standup_key is not None:
        project, day = standup_key
        if reservation := writekeys.reservation(store.data_root, "standup", request, payload):
            day = reservation["target"]
        standup_key = project, day
        body["for_date"] = day
    same: Callable[[dict[str, str]], bool] | None = None
    natural_retry = False
    prior = None
    if standup_key is None:
        prior = writekeys.reservation(store.data_root, resource, request, payload) if request else None
        if prior is not None:
            eid = prior["target"]
            natural_retry = prior["detail"]["natural"]
        else:
            natural_retry = bool(request) and automatic
            eid = fixed_id or (ent.id_prefix + request[:8] if request and not natural_retry else mint_id(ent, body, seed_extra))
    else:
        project, day = standup_key
        eid = ent.id_prefix + hashlib.sha256(f"{project}|{day}".encode()).hexdigest()[:8]

        def same_standup(saved: dict[str, str]) -> bool:
            return saved.get("id") == eid or _standup_identity(saved) == standup_key

        same = same_standup
        # A legacy row can cover the same day without a stored for_date.
        sent.discard("for_date")
    similar: list[dict[str, Any]] = []
    if ent.name == "decision" and store.query_one(f"SELECT id FROM {ent.view} WHERE id = ?", (eid,)) is None:
        # A warning, never a refusal: the decision already logged that this
        # one is most like, read before this one is written.
        from .similarlib import similar_decisions
        similar = similar_decisions(store, str(body.get("project") or ""),
                                    str(body.get(ent.headline_field) or ""), exclude=eid)
        for d in similar:
            warnings.append(
                f"A similar decision is already logged: {d['id']} \"{d['decision'][:160]}\" "
                f"({d['created']}). Nothing was refused; if this one changes it, say so in why.")

    md_ref, md_path = doc_path(store, ent, {**body, "md_ref": ""}, eid)
    body["md_ref"] = md_ref

    row = dict(body)
    row["id"] = eid
    # Even a repost that saw a row in the view waits for the append lock.
    # Only the winner publishes its document before releasing that lock.
    keyed = bool(request and standup_key is None and not natural_retry)

    def remember_target(*, accepted: bool = False) -> None:
        if request and standup_key is None:
            writekeys.reserve(store.data_root, resource, request, payload, eid,
                              detail={"natural": natural_retry}, accepted=accepted and natural_retry)

    def remember_standup() -> None:
        if request and standup_key is not None:
            # Pin the covered day only after accepting this write.
            writekeys.reserve(store.data_root, "standup", request, payload, standup_key[1])

    def write_detail() -> None:
        remember_target()
        marker = {"write_request": [request, payload]} if keyed or natural_retry else {}
        detail = build_detail({**body, **marker}, eid)
        if (keyed or natural_retry) and ent.name == "task" and seed_extra:
            from .turns import Turn, build_task_doc

            head = frontmatter.block(detail)[0]
            detail = build_task_doc(head, [Turn(1, "", "", seed_extra)])
        atomic_write(md_path, detail)

    def confirm_target() -> None:
        remember_target(accepted=True)

    after_append = None if keyed else confirm_target if natural_retry else write_detail
    before_append = write_detail if keyed or natural_retry else None
    if request and standup_key is not None:
        before_append = remember_standup
    path = store.data_root / ent.csv
    is_task = ent.name == "task"
    appended = None
    with acquire_flock(lock_path(path), mode="a") if is_task else nullcontext():
        observed = store.task_append_prefix() if is_task else None
        raced = append_if_absent(path, ent.columns, row, same=same, held=is_task,
                                before_append=before_append, after_append=after_append)
        if observed is not None and raced is None:
            before, prefix = observed
            appended = TaskAppend(before, store.task_source_version(), row, prefix)
    if raced is not None:
        eid = raced["id"]
        if standup_key is not None and _standup_identity(raced) != standup_key:
            raise HTTPException(status_code=409, detail="This standup ID already belongs to another day or project.")

    if is_task:
        store.rebuild_tasks(appended)
    else:
        store.rebuild()
    stored = store.query_one(f"SELECT * FROM {ent.view} WHERE id = ?", (eid,))
    if raced is not None and stored is not None:
        accepted = bool(prior and prior.get("accepted"))
        if keyed or (natural_retry and not accepted):
            path = resolve_under(store.data_root, raced.get("md_ref") or "")
            header, _ = frontmatter.meta(path.read_text(encoding="utf-8")) if path else ({}, "")
            accepted = (header or {}).get("write_request") == [request, payload]
            if keyed and not accepted:
                raise writekeys.conflict()
        if not keyed and not accepted and strict and (differs := repost_differs(store, ent, sent, body, raced)):
            _refuse_repost(ent, eid, differs)
        remember_target(accepted=True)
        remember_standup()
        l2, l3, l4 = read_detail(store.data_root, stored.get("md_ref") or "")
        return create_answer(
            {"metadata": stored, "l2": l2, "l3": l3, "l4": l4,
             "text": named_text(ent, stored, l2, l3, l4)},
            existing=True, warnings=warnings,
        )
    if stored is None:
        raise HTTPException(
            status_code=500,
            detail=f"The {ent.name} entry was saved, but the list does not show it yet.",
        )
    out = {
        "metadata": stored,
        "l2": body.get("l2", ""),
        "l3": list(body.get("l3", [])) if isinstance(body.get("l3"), list) else [],
        "l4": body.get("l4", ""),
    }
    out["text"] = named_text(ent, stored, out["l2"], out["l3"], out["l4"])
    if ent.name == "decision":
        out["similar"] = similar
    return create_answer(out, warnings=warnings)
