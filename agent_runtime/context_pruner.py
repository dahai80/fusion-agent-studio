import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_TRACEBACK_HEAD = "Traceback (most recent call last):"
_DEBUG_LINE_RE = re.compile(
    r"^\s*(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+)?(?:DEBUG|TRACE)\b.*$",
    re.MULTILINE,
)
_SUCCESS_MARKER_RE = re.compile(
    r"\b(all tests passed|tests? passed|PASSED|OK\b|build succeeded|exit code 0|fixed|resolved)\b",
    re.IGNORECASE,
)
_DEFAULT_KEEP_TRACEBACK_LINES = 5
_CHARS_PER_TOKEN = 4

RULE_STACK_TRACE = "stack_trace_truncate"
RULE_DEDUP_ERRORS = "repeated_error_dedup"
RULE_DROP_RESOLVED = "resolved_issue_removal"
RULE_STRIP_BOILERPLATE = "boilerplate_strip"
RULE_LOG_VERBOSITY = "log_verbosity_reduction"

ALL_RULE_NAMES = (
    RULE_STACK_TRACE,
    RULE_DEDUP_ERRORS,
    RULE_DROP_RESOLVED,
    RULE_STRIP_BOILERPLATE,
    RULE_LOG_VERBOSITY,
)


@dataclass
class PruneRule:
    name: str
    enabled: bool = True


def _estimate_tokens(text: str) -> int:
    return (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


def _iter_traceback_blocks(text: str):
    start = 0
    while True:
        idx = text.find(_TRACEBACK_HEAD, start)
        if idx < 0:
            return
        block_end = text.find("\n\n", idx)
        if block_end < 0:
            block_end = len(text)
        yield idx, block_end
        start = block_end


def _rule_stack_trace(messages, keep_last=_DEFAULT_KEEP_TRACEBACK_LINES):
    changed = False
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, str) or _TRACEBACK_HEAD not in content:
            continue
        blocks = list(_iter_traceback_blocks(content))
        if not blocks:
            continue
        new_parts = []
        cursor = 0
        for idx, end in blocks:
            block = content[idx:end]
            lines = block.splitlines()
            if len(lines) > keep_last:
                removed = len(lines) - keep_last
                truncated = "\n".join(lines[:1] + lines[-keep_last:])
                truncated += f"\n... ({removed} stack frames removed)"
                new_parts.append(content[cursor:idx])
                new_parts.append(truncated)
                cursor = end
                changed = True
        if changed and cursor:
            new_parts.append(content[cursor:])
            msg["content"] = "".join(new_parts)
    return changed


def _error_signature(content: str):
    idx = content.find(_TRACEBACK_HEAD)
    if idx < 0:
        return None
    end = content.find("\n\n", idx)
    block = content[idx:] if end < 0 else content[idx:end]
    last_line = ""
    for line in block.splitlines():
        if line.strip() and not line.startswith(" "):
            last_line = line.strip()
    return (block.splitlines()[0], last_line)


def _rule_dedup_errors(messages):
    seen = {}
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        sig = _error_signature(content)
        if sig is not None:
            seen.setdefault(sig, []).append(i)
    changed = False
    for indexes in seen.values():
        if len(indexes) < 2:
            continue
        for i in indexes[:-1]:
            messages[i]["content"] = (
                "[pruned: identical error reported later, latest instance kept]"
            )
            changed = True
    return changed


def _rule_drop_resolved(messages):
    sig_positions = {}
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        sig = _error_signature(content)
        if sig is not None:
            sig_positions.setdefault(sig, []).append(i)
    success_after = [False] * len(messages)
    for i in range(len(messages) - 1, -1, -1):
        content = messages[i].get("content")
        later_success = (
            isinstance(content, str) and bool(_SUCCESS_MARKER_RE.search(content))
        )
        success_after[i] = later_success or success_after[i + 1]
    changed = False
    for indexes in sig_positions.values():
        for i in indexes:
            if success_after[min(i + 1, len(messages) - 1)] and i < len(messages) - 1:
                messages[i]["content"] = "[pruned: error block resolved by a later success]"
                changed = True
    return changed


def _msg_key(msg):
    content = msg.get("content")
    return (msg.get("role"), content if isinstance(content, str) else None)


def _rule_strip_boilerplate(messages):
    if len(messages) < 2:
        return False
    last_index = len(messages) - 1
    first_seen = {}
    changed = False
    for i, msg in enumerate(messages):
        key = _msg_key(msg)
        if key[1] is None or not key[1].strip():
            continue
        if i == last_index:
            continue
        if key in first_seen:
            messages[i]["content"] = (
                "[pruned: identical boilerplate retained earlier in context]"
            )
            changed = True
        else:
            first_seen[key] = i
    return changed


def _rule_log_verbosity(messages):
    changed = False
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, str) or not content:
            continue
        stripped, n = _DEBUG_LINE_RE.subn("", content)
        if n:
            msg["content"] = re.sub(r"\n{3,}", "\n\n", stripped)
            changed = True
    return changed


_RULE_FUNCS = {
    RULE_STACK_TRACE: _rule_stack_trace,
    RULE_DEDUP_ERRORS: _rule_dedup_errors,
    RULE_DROP_RESOLVED: _rule_drop_resolved,
    RULE_STRIP_BOILERPLATE: _rule_strip_boilerplate,
    RULE_LOG_VERBOSITY: _rule_log_verbosity,
}


class ContextPruner:
    def __init__(self, rules=None, max_prompt_tokens=32000):
        if rules is None:
            self.rules = [PruneRule(name) for name in ALL_RULE_NAMES]
        else:
            self.rules = list(rules)
        self.max_prompt_tokens = max_prompt_tokens
        self._tokens_saved = 0

    @property
    def tokens_saved(self) -> int:
        return self._tokens_saved

    def enabled_rules(self):
        return [r.name for r in self.rules if r.enabled and r.name in _RULE_FUNCS]

    def prune(self, messages):
        if not isinstance(messages, list) or not messages:
            return messages
        enabled = self.enabled_rules()
        if not enabled:
            return messages
        before_chars = sum(
            len(m.get("content") or "")
            for m in messages
            if isinstance(m, dict)
        )
        before_tokens = _estimate_tokens("x" * before_chars)
        # never mutate the caller's history: shallow-copy each message
        working = [dict(m) if isinstance(m, dict) else m for m in messages]
        for name in enabled:
            func = _RULE_FUNCS[name]
            try:
                func(working)
            except Exception as exc:
                logger.warning("context prune rule %s failed: %s", name, exc)
        after_chars = sum(
            len(m.get("content") or "")
            for m in working
            if isinstance(m, dict)
        )
        after_tokens = _estimate_tokens("x" * after_chars)
        saved = max(before_tokens - after_tokens, 0)
        self._tokens_saved += saved
        if saved:
            logger.info(
                "context pruned: rules=%s before_tokens=%d after_tokens=%d saved=%d",
                enabled,
                before_tokens,
                after_tokens,
                saved,
            )
        return working
