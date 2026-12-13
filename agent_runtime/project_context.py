"""Project context — deterministic always-on instruction loading (CLAUDE.md parity).

Memory recall is similarity-based: project conventions, build commands, and
style rules surface only when the FTS5 query happens to match. Claude Code
solves the same problem with CLAUDE.md — a small instruction file loaded
deterministically into every session. This module is that mechanism:

- user-level:  ``~/.fusion-agent-studio/CONTEXT.md``
- project:     ``<project>/.fusion-agent-studio/CONTEXT.md``
- claude-compat: ``<project>/.claude/CLAUDE.md`` (read-only compat — a
  project that already maintains Claude Code instructions gets them for
  free), then ``<project>/AGENTS.md``

Files are concatenated in that order under section headers, with a hard
per-file and total character cap so a runaway context file cannot crowd out
working memory. An mtime cache avoids re-reading unchanged files on every
execution. Subagents do NOT inherit the full context (their isolation
contract keeps the parent brief small) — they can opt in via
``load_project_context`` when needed.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .paths import studio_home

logger = logging.getLogger(__name__)

# Per-file and total caps (characters). 30KB total ≈ 7.5k heuristic tokens —
# well under the N15 memory-injection budget philosophy: context must not
# crowd out working memory.
_PER_FILE_MAX_CHARS = 20_000
_TOTAL_MAX_CHARS = 30_000

CONTEXT_FILENAME = "CONTEXT.md"
_CLAUDE_COMPAT_DIR = ".claude"
_CLAUDE_COMPAT_FILE = "CLAUDE.md"
_AGENTS_COMPAT_FILE = "AGENTS.md"

# mtime -> rendered content cache (module level; daemon process lifetime).
_cache: dict[Path, tuple[float, str]] = {}


def resolve_project_dir(project_dir: str = "") -> Path:
    # Same convention as subagent_defs.discover / SkillsStore: explicit
    # argument > FUSION_PROJECT_DIR > cwd.
    if project_dir:
        return Path(project_dir)
    env_dir = os.environ.get("FUSION_PROJECT_DIR", "")
    if env_dir:
        return Path(env_dir)
    return Path.cwd()


def _read_capped(path: Path) -> str:
    """Read a context file, honoring per-file cap + mtime cache."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    cached = _cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("project context read failed %s: %s", path, e)
        return ""
    if len(text) > _PER_FILE_MAX_CHARS:
        text = text[:_PER_FILE_MAX_CHARS] + "\n…[truncated]"
    _cache[path] = (mtime, text)
    return text


def clear_context_cache() -> None:
    _cache.clear()


def load_project_context(project_dir: str = "") -> str:
    """Load the deterministic context block for this session.

    Returns "" when no context files exist (zero overhead for projects that
    don't use the mechanism). Section headers name the source file so the
    model can attribute the instructions.
    """
    project = resolve_project_dir(project_dir)

    candidates: list[tuple[str, Path]] = []
    candidates.append(("user", studio_home() / CONTEXT_FILENAME))
    candidates.append(("project", project / ".fusion-agent-studio" / CONTEXT_FILENAME))
    candidates.append(("project-claude-compat", project / _CLAUDE_COMPAT_DIR / _CLAUDE_COMPAT_FILE))
    candidates.append(("project-agents-compat", project / _AGENTS_COMPAT_FILE))

    sections: list[str] = []
    total = 0
    for label, path in candidates:
        if total >= _TOTAL_MAX_CHARS:
            logger.info("project context total cap reached (%d chars)", total)
            break
        text = _read_capped(path)
        if not text.strip():
            continue
        remaining = _TOTAL_MAX_CHARS - total
        if len(text) > remaining:
            text = text[:remaining] + "\n…[truncated]"
        sections.append(f"<context source=\"{label}:{path}\">\n{text.strip()}\n</context>")
        total += len(text) + 1

    if not sections:
        return ""
    logger.info("project context loaded: %d section(s), %d chars", len(sections), total)
    return "\n".join(sections)
