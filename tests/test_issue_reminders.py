"""Unified system-reminder injection (P2-10).

Before reminders.py there were several ad-hoc mid-run injection sites, each
with its own tagging/dedup/size conventions. This pins the unified format
(``[reminder:<kind>] body``), the dedup window, the size cap, and the
hit_provenance record. The WF-1 anti-forgetting summary and hook context
write-back both ride this channel now.
"""

from __future__ import annotations

from agent_runtime.context import AgentContext
from agent_runtime.reminders import (
    REMINDER_MAX_CHARS_DEFAULT,
    format_reminder,
    inject_reminder,
    is_duplicate,
)


def _ctx():
    return AgentContext(session_id="s1")


class TestFormatReminder:
    def test_basic_format(self):
        assert format_reminder("budget", "70% spent") == "[reminder:budget] 70% spent"

    def test_empty_body_is_empty_string(self):
        assert format_reminder("kind", "  ") == ""
        assert format_reminder("kind", "") == ""

    def test_empty_kind_defaults_to_note(self):
        assert format_reminder("", "hi") == "[reminder:note] hi"
        assert format_reminder("  ", "hi") == "[reminder:note] hi"

    def test_truncation(self):
        text = format_reminder("k", "A" * 5000, max_chars=100)
        assert len(text) < 150
        assert text.endswith("…[truncated]")

    def test_default_cap(self):
        text = format_reminder("k", "B" * (REMINDER_MAX_CHARS_DEFAULT + 1))
        assert text.endswith("…[truncated]")


class TestInjectReminder:
    def test_injects_system_message_and_provenance(self):
        ctx = _ctx()
        ok = inject_reminder(ctx, "artifact_summary", "5 artifacts active")
        assert ok is True
        last = ctx.messages[-1]
        assert last["role"] == "system"
        assert last["content"] == "[reminder:artifact_summary] 5 artifacts active"
        records = ctx.hit_provenance["reminders"]
        assert len(records) == 1 and records[0]["kind"] == "artifact_summary"

    def test_dedup_suppresses_identical_repeat(self):
        ctx = _ctx()
        assert inject_reminder(ctx, "budget", "80% spent") is True
        assert inject_reminder(ctx, "budget", "80% spent") is False
        assert len(ctx.messages) == 1
        # Different body -> injects again.
        assert inject_reminder(ctx, "budget", "90% spent") is True

    def test_dedup_window_is_bounded(self):
        ctx = _ctx()
        assert inject_reminder(ctx, "k", "early note", dedup=False)
        # Push the early note out of the dedup scan window.
        for i in range(30):
            inject_reminder(ctx, "filler", f"filler {i}", dedup=False)
        # Same text as the very first reminder — outside the window now.
        assert inject_reminder(ctx, "k", "early note") is True

    def test_dedup_disabled_always_injects(self):
        ctx = _ctx()
        assert inject_reminder(ctx, "k", "same", dedup=False) is True
        assert inject_reminder(ctx, "k", "same", dedup=False) is True

    def test_empty_body_injects_nothing(self):
        ctx = _ctx()
        assert inject_reminder(ctx, "k", "  ") is False
        assert ctx.messages == []

    def test_node_id_tagged(self):
        ctx = _ctx()
        inject_reminder(ctx, "k", "with node", node_id="llm1")
        assert ctx.messages[-1].get("_node_id") == "llm1"


class TestIsDuplicate:
    def test_scans_recent_messages_only(self):
        ctx = _ctx()
        ctx.add_message("system", "[reminder:k] target")
        for i in range(25):
            ctx.add_message("user", f"u{i}")
        assert is_duplicate(ctx, "[reminder:k] target") is False  # outside window
        assert is_duplicate(ctx, "[reminder:k] target", last_n=50) is True

    def test_missing_messages_attr(self):
        assert is_duplicate(object(), "anything") is False
