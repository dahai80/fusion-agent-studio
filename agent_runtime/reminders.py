"""Unified system-reminder injection — one channel for mid-run notices.

Before this module there were several ad-hoc mid-run injection sites, each
with its own tagging, dedup, and size conventions (WF-1 anti-forgetting
artifact summary, hook additional_context write-back, per-call artifact
snapshots). This module gives them one uniform format, one dedup rule, one
size cap, and one provenance record, so future notices (external file
changes, budget warnings, expiring todos) plug in without re-inventing the
plumbing — Claude Code's system-reminder mechanism, adapted.

Format: ``[reminder:<kind>] <body>`` — a stable tag naming the reminder kind
precedes the body, so the model can attribute the note and the compactor can
reclaim it with its host message.

Two usage shapes:
- ``inject_reminder`` — appends a role="system" message to ctx.messages
  (persistent reminders: summaries, warnings).
- ``format_reminder`` — returns the tagged text only, for callers that must
  attach the note to an existing message (hook context rides the trailing
  tool result, because the agent loop's continuation predicate keys on the
  last message being role=="tool").
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

REMINDER_MAX_CHARS_DEFAULT = 2000
# Dedup scans only recent messages — old reminders age out of the window and
# may legitimately repeat after compaction clears history.
_DEDUP_SCAN_WINDOW = 20


def format_reminder(kind: str, body: str, max_chars: int = REMINDER_MAX_CHARS_DEFAULT) -> str:
    """Render the uniformly tagged reminder text ("" when body is empty)."""
    kind = (kind or "note").strip() or "note"
    text = (body or "").strip()
    if not text:
        return ""
    if len(text) > max_chars:
        text = text[:max_chars] + "…[truncated]"
    return f"[reminder:{kind}] {text}"


def is_duplicate(ctx, text: str, last_n: int = _DEDUP_SCAN_WINDOW) -> bool:
    """True when an identical reminder text already appears in recent messages."""
    msgs = getattr(ctx, "messages", None) or []
    for msg in msgs[-last_n:]:
        if str(msg.get("content", "")) == text:
            return True
    return False


def inject_reminder(
    ctx,
    kind: str,
    body: str,
    *,
    dedup: bool = True,
    max_chars: int = REMINDER_MAX_CHARS_DEFAULT,
    node_id: str = "",
) -> bool:
    """Append a role="system" reminder to ctx.messages.

    Returns False when the body was empty or dedup suppressed a repeat.
    Provenance rides ctx.hit_provenance["reminders"] for observability.
    """
    text = format_reminder(kind, body, max_chars)
    if not text:
        return False
    if dedup and is_duplicate(ctx, text):
        return False
    ctx.add_message("system", text)
    if node_id and getattr(ctx, "messages", None):
        ctx.messages[-1]["_node_id"] = node_id
    hp = getattr(ctx, "hit_provenance", None)
    if isinstance(hp, dict):
        hp.setdefault("reminders", []).append(
            {"kind": kind, "chars": len(text), "at": round(time.time(), 3)}
        )
    logger.info("reminder injected kind=%s chars=%d dedup=%s", kind, len(text), dedup)
    return True
