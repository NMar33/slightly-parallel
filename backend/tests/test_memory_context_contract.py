"""Contract, strict validation, profile priority, and envelope tests for
``backend.mcp_memory_context`` and Stage 2 ``59-chat-memory.md`` contract text.

100% synthetic IDs (no live IDs or operator paths).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend import contract_parts, mcp_memory_context as mc

_REPO = Path(__file__).resolve().parents[2]


def test_target_validation_chat_task_core_and_cross_field_refusals() -> None:
    # Chat target inherits caller_chat and accepts local or parent-prefixed topic.
    req_chat = mc.validate_memory_context_request(
        {"target": {"kind": "chat", "topic": "synth-parent/tp_02"}, "budget": 4000},
        default_caller_chat="synth-chat-a",
        default_project="DEMO",
    )
    assert req_chat["target"] == {"kind": "chat", "chat": "synth-chat-a", "topic": "synth-parent/tp_02"}
    assert req_chat["budget"] == 4000
    assert req_chat["explore"] == 0.0
    assert req_chat["focus"] is None
    assert req_chat["entry_mode"] == "unknown"
    assert req_chat["project"] == "DEMO"
    assert req_chat["explicit_fields"] == ["budget"]

    # Task and core targets accept valid synthetic IDs.
    req_task = mc.validate_memory_context_request(
        {"target": {"kind": "task", "task": "tk_synth_one"}, "budget": 2000, "explore": 0.25},
        default_caller_chat="synth-chat-a",
    )
    assert req_task["target"] == {"kind": "task", "task": "tk_synth_one"}
    assert req_task["explore"] == 0.25

    req_core = mc.validate_memory_context_request(
        {"target": {"kind": "core", "core": "cr_synth_one"}, "budget": 1500},
        default_caller_chat="synth-chat-a",
    )
    assert req_core["target"] == {"kind": "core", "core": "cr_synth_one"}

    # Cross-field pollution, empty/bad IDs, and unknown keys (P23) all fail with 422.
    invalid_bodies = [
        {"target": {"kind": "chat", "task": "tk_synth_one"}, "budget": 2000},
        {"target": {"kind": "chat", "core": "cr_synth_one"}, "budget": 2000},
        {"target": {"kind": "chat", "topic": "bad_topic"}, "budget": 2000},
        {"target": {"kind": "task", "task": "not_a_task"}, "budget": 2000},
        {"target": {"kind": "task", "task": "tk_synth_one", "chat": "synth-chat-a"}, "budget": 2000},
        {"target": {"kind": "core", "core": "bad_core"}, "budget": 2000},
        {"target": {"kind": "core", "core": "cr_synth_one", "topic": "tp_01"}, "budget": 2000},
        {"target": {"kind": "unknown_kind"}, "budget": 2000},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "extra_field": 1},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "caller_chat": "synth-chat-a"},
    ]
    for body in invalid_bodies:
        with pytest.raises(mc.MemoryContextValidationError) as exc_info:
            mc.validate_memory_context_request(body, default_caller_chat="synth-chat-a")
        assert exc_info.value.status_code == 422


def test_budget_required_outside_compact_handover_and_min_1500_everywhere() -> None:
    # Missing budget outside compact/handover -> 422.
    for mode in ("fresh", "resume", "unknown"):
        with pytest.raises(mc.MemoryContextValidationError, match="budget is required") as exc_info:
            mc.validate_memory_context_request(
                {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": mode},
                default_caller_chat="synth-chat-a",
            )
        assert exc_info.value.status_code == 422

    # Explicit budget < 1500 is refused EVERYWHERE, including compact and handover.
    for mode in ("fresh", "compact", "handover"):
        with pytest.raises(mc.MemoryContextValidationError, match=">= 1500") as exc_info:
            mc.validate_memory_context_request(
                {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": mode, "budget": 1499},
                default_caller_chat="synth-chat-a",
            )
        assert exc_info.value.status_code == 422

    # Bool is NEVER accepted as int/float for budget, explore, or focus fields.
    for bad_body in (
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": True},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "explore": True},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "explore": 1.1},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "explore": -0.1},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "focus": {"mode": "last", "count": True}},
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "budget": 2000, "focus": {"mode": "last", "count": 5, "boost": False}},
    ):
        with pytest.raises(mc.MemoryContextValidationError) as exc_info:
            mc.validate_memory_context_request(bad_body, default_caller_chat="synth-chat-a")
        assert exc_info.value.status_code == 422


def test_per_field_priority_profile_exp_arm_explicit_in_compact_and_handover() -> None:
    settings_doc = {
        "memory": {
            "compact_budget": 15_000,
            "compact_focus_count": 35,
            "compact_focus_boost": 1.5,
        },
    }
    # 1. Pure profile defaults when budget and focus omitted in compact.
    req_profile = mc.validate_memory_context_request(
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": "compact"},
        default_caller_chat="synth-chat-a",
        settings_doc=settings_doc,
    )
    assert req_profile["budget"] == 15_000
    assert req_profile["focus"] == {"mode": "last", "count": 35, "boost": 1.5}
    assert req_profile["explicit_fields"] == []

    # 2. exp_arm overrides only the fields it supplies; profile fills the rest.
    req_exp = mc.validate_memory_context_request(
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": "handover"},
        default_caller_chat="synth-chat-a",
        settings_doc=settings_doc,
        exp_arm_overrides={"focus_boost": 3.0},
    )
    assert req_exp["budget"] == 15_000
    assert req_exp["focus"] == {"mode": "last", "count": 35, "boost": 3.0}

    # 3. Partial explicit focus {"boost": 4.0} overrides ONLY boost, preserving count from exp_arm!
    req_partial = mc.validate_memory_context_request(
        {
            "target": {"kind": "chat", "chat": "synth-chat-a"},
            "entry_mode": "compact",
            "focus": {"boost": 4.0},
        },
        default_caller_chat="synth-chat-a",
        settings_doc=settings_doc,
        exp_arm_overrides={"budget": 18_000, "focus_count": 50, "focus_boost": 1.0},
    )
    assert req_partial["budget"] == 18_000
    assert req_partial["focus"] == {"mode": "last", "count": 50, "boost": 4.0}
    assert req_partial["explicit_fields"] == ["focus.boost"]

    # 3b. Flat load_memory_settings-style settings_doc keys also populate compact profile.
    req_flat = mc.validate_memory_context_request(
        {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": "compact"},
        default_caller_chat="synth-chat-a",
        settings_doc={
            "memory.compact_budget": 14_000,
            "memory.compact_focus_count": 25,
            "memory.compact_focus_boost": 2.5,
        },
    )
    assert req_flat["budget"] == 14_000
    assert req_flat["focus"] == {"mode": "last", "count": 25, "boost": 2.5}

    # 4. Profile or experiment budget < 1500 is refused with 422.
    with pytest.raises(mc.MemoryContextValidationError, match=">= 1500"):
        mc.validate_memory_context_request(
            {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": "compact"},
            default_caller_chat="synth-chat-a",
            settings_doc={"memory": {"compact_budget": 1000}},
        )
    with pytest.raises(mc.MemoryContextValidationError, match=">= 1500"):
        mc.validate_memory_context_request(
            {"target": {"kind": "chat", "chat": "synth-chat-a"}, "entry_mode": "compact"},
            default_caller_chat="synth-chat-a",
            settings_doc=settings_doc,
            exp_arm_overrides={"budget": 1200},
        )


def test_focus_last_and_range_validation_rules() -> None:
    # mode="last": default boost=2.0.
    req_last = mc.validate_memory_context_request(
        {"target": {"kind": "task", "task": "tk_synth_one"}, "budget": 3000, "focus": {"mode": "last", "count": 12}},
        default_caller_chat="synth-chat-a",
    )
    assert req_last["focus"] == {"mode": "last", "count": 12, "boost": 2.0}

    # mode="range": inherits chat from target.kind=="chat", accepts turns/fragments/topic (strictly one).
    req_turns = mc.validate_memory_context_request(
        {
            "target": {"kind": "chat", "chat": "synth-chat-a"},
            "budget": 3000,
            "focus": {"mode": "range", "turns": [5, 10]},
        },
        default_caller_chat="synth-chat-a",
    )
    assert req_turns["focus"] == {
        "mode": "range",
        "chat": "synth-chat-a",
        "turns": [5, 10],
        "boost": 2.0,
        "shoulder": 10,
    }

    req_frags = mc.validate_memory_context_request(
        {
            "target": {"kind": "task", "task": "tk_synth_one"},
            "budget": 3000,
            "focus": {
                "mode": "range",
                "chat": "synth-chat-b",
                "fragments": ["fr_01", "synth-chat-b/fr_02", "fr_01"],
                "shoulder": 0,
                "boost": 3.5,
            },
        },
        default_caller_chat="synth-chat-a",
    )
    assert req_frags["focus"] == {
        "mode": "range",
        "chat": "synth-chat-b",
        "fragments": ["fr_01", "synth-chat-b/fr_02"],
        "boost": 3.5,
        "shoulder": 0,
    }

    req_topic = mc.validate_memory_context_request(
        {
            "target": {"kind": "core", "core": "cr_synth_one"},
            "budget": 3000,
            "focus": {"mode": "range", "chat": "synth-chat-b", "topic": "synth-chat-b/tp_03"},
        },
        default_caller_chat="synth-chat-a",
    )
    assert req_topic["focus"]["topic"] == "synth-chat-b/tp_03"

    # Invalid range specs: missing chat on non-chat target, zero/two bounds, inverted turns, empty fragments.
    bad_focuses = [
        {"mode": "range", "turns": [1, 3]},  # missing chat for task target
        {"mode": "range", "chat": "synth-chat-b"},  # 0 bounds
        {"mode": "range", "chat": "synth-chat-b", "turns": [1, 3], "topic": "tp_01"},  # 2 bounds
        {"mode": "range", "chat": "synth-chat-b", "turns": [5, 2]},  # start > end
        {"mode": "range", "chat": "synth-chat-b", "turns": [0, 2]},  # start < 1
        {"mode": "range", "chat": "synth-chat-b", "fragments": []},  # empty list
        {"mode": "range", "chat": "synth-chat-b", "fragments": ["bad_id"]},
        {"mode": "range", "chat": "synth-chat-b", "turns": [1, 2], "shoulder": -1},
    ]
    for bad_focus in bad_focuses:
        with pytest.raises(mc.MemoryContextValidationError) as exc_info:
            mc.validate_memory_context_request(
                {"target": {"kind": "task", "task": "tk_synth_one"}, "budget": 3000, "focus": bad_focus},
                default_caller_chat="synth-chat-a",
            )
        assert exc_info.value.status_code == 422


def test_hook_endpoint_self_identity_guard_and_metadata() -> None:
    ok_req = mc.validate_memory_context_request(
        {
            "caller_chat": "synth-chat-a",
            "entry_mode": "compact",
            "source_tool": "hook_compact",
            "delivery_key": ["ses-01", "boundary-42"],
            "session_id": "ses-01",
            "after_turn": 12,
        },
        default_project="DEMO",
        is_hook_endpoint=True,
        url_agent_id="synth-chat-a",
    )
    assert ok_req["target"] == {"kind": "chat", "chat": "synth-chat-a"}
    assert ok_req["caller_chat"] == "synth-chat-a"
    assert ok_req["source_tool"] == "hook_compact"
    assert ok_req["delivery_key"] == ["ses-01", "boundary-42"]
    assert ok_req["after_turn"] == 12
    assert ok_req["budget"] == 15_000
    assert ok_req["focus"] == {"mode": "last", "count": 35, "boost": 1.5}

    # Mismatched caller_chat vs url_agent_id -> 403 refusal.
    with pytest.raises(mc.MemoryContextValidationError) as exc_mismatch:
        mc.validate_memory_context_request(
            {"caller_chat": "synth-chat-other", "entry_mode": "compact", "source_tool": "hook_compact"},
            is_hook_endpoint=True,
            url_agent_id="synth-chat-a",
        )
    assert exc_mismatch.value.status_code == 403

    # Missing caller_chat or invalid source_tool / delivery_key -> 422.
    for bad in (
        {"entry_mode": "compact", "source_tool": "hook_compact"},
        {"caller_chat": "synth-chat-a", "entry_mode": "compact", "source_tool": "bad_source"},
        {"caller_chat": "synth-chat-a", "entry_mode": "compact", "delivery_key": ["only-one"]},
        {"caller_chat": "synth-chat-a", "entry_mode": "compact", "turn": 0},
    ):
        with pytest.raises(mc.MemoryContextValidationError) as exc_bad:
            mc.validate_memory_context_request(bad, is_hook_endpoint=True, url_agent_id="synth-chat-a")
        assert exc_bad.value.status_code == 422


def test_mcp_schemas_envelope_kv_cache_safety_and_contract_sync() -> None:
    # Schemas expose canonical names and bounds.
    assert mc.MEMORY_CONTEXT_TOOL_SCHEMA["name"] == "memory_context"
    props = mc.MEMORY_CONTEXT_TOOL_SCHEMA["inputSchema"]["properties"]
    assert props["budget"]["minimum"] == mc.MIN_CONTEXT_BUDGET_TOKENS
    assert props["target"]["properties"]["kind"]["enum"] == ["chat", "task", "core"]
    assert mc.READ_ID_PARAM_SCHEMA["type"] == "string"
    assert "slice_expired" in mc.READ_ID_PARAM_SCHEMA["description"]

    # Envelope places read_id outside packet and strips any accidental leading read_id line.
    env = mc.build_memory_context_envelope(
        read_id="mr_synth001",
        packet="[SP read_id: mr_synth001]\n\n# Context Header\nBody line.",
        target={"kind": "chat", "chat": "synth-chat-a"},
        budget=4000,
        tokens_est=1250,
        entry_mode="fresh",
        explore=0.0,
        exp_arm="mid",
        extra_meta={"collapsed_count": 3},
    )
    assert env["read_id"] == "mr_synth001"
    assert env["packet"] == "# Context Header\nBody line."
    assert not env["packet"].lstrip().startswith("mr_synth001")
    assert env["meta"]["budget"] == 4000
    assert env["meta"]["tokens_est"] == 1250
    assert env["meta"]["exp_arm"] == "mid"
    assert env["meta"]["collapsed_count"] == 3

    # Compact envelope omits inactive exp_arm and empty extra_meta fields.
    env_compact = mc.build_memory_context_envelope(
        read_id="mr_synth002",
        packet="# Context Header\nCompact body.",
        target={"kind": "chat", "chat": "synth-chat-a"},
        budget=4000,
        tokens_est=400,
        entry_mode="fresh",
        explore=0.0,
        exp_arm="",
        extra_meta={"note": "", "empty_list": [], "none_val": None, "collapsed_count": 0},
    )
    assert "exp_arm" not in env_compact["meta"]
    assert "note" not in env_compact["meta"]
    assert "empty_list" not in env_compact["meta"]
    assert "none_val" not in env_compact["meta"]
    assert env_compact["meta"]["collapsed_count"] == 0

    # Contract part 59-chat-memory.md mentions memory_context + read_id + slice_expired
    # and keeps SLIGHTLY-PARALLEL.md synchronized with compose(load_parts(repo)).
    parts = contract_parts.load_parts(_REPO)
    mem_part = next(p for p in parts if p.key == "chat-memory")
    for required in ("memory_context", "1500", "read_id", "slice_expired"):
        assert required in mem_part.body
    for forbidden in ("L1", "L2", "L3", "L4", "domains", "agent_id"):
        assert forbidden not in mem_part.body
    assert contract_parts.compose(parts) == (_REPO / "SLIGHTLY-PARALLEL.md").read_text(encoding="utf-8")


def test_transfer_lists_only_selected_sources_and_bounds_header() -> None:
    from backend import chatmemory, memory_pack_engine

    sources = {f"synth-{n}": "память чата выключена" for n in range(8)}
    sources["active"] = ""
    bundle = {
        "budget": 5000, "header_cap": 500, "header_text": "Header",
        "target": {"id": "active"}, "allowed_cutoffs": {}, "transfer_sources": sources,
    }
    packed = memory_pack_engine.pack_and_render_bundle(bundle)
    assert "Передано: 0 элементов" in packed["packet"]
    assert "(+4)" in packed["packet"]
    assert packed["transfer"]["transferred"] == []
    assert len(packed["transfer"]["not_transferred"]) == 9
    assert packed["transfer"]["not_transferred"][-1]["reason"] == "0 элементов прошли отсечку/порог/бюджет"
    assert chatmemory.estimate_tokens(packed["packet"]) <= 500
    packed = memory_pack_engine.pack_and_render_bundle({**bundle, "header_cap": 150})
    assert "Передано: 0 элементов" in packed["packet"]
    assert "Не передано:" in packed["packet"]
    assert chatmemory.estimate_tokens(packed["packet"]) <= 150
