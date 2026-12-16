from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import yaml

from .memory_engine import MemoryEngine
from .paths import studio_home
from .subagent_defs import AgentDefinition

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MEMORY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _valid_id(value) -> str:
    agent_id = str(value or "").strip()
    if not _ID_RE.fullmatch(agent_id):
        raise ValueError("id must contain only letters, numbers, underscores, and hyphens")
    return agent_id


@contextmanager
def _connect(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
        conn.commit()
    finally:
        conn.close()


def find_relevant_memories(query: str, memory_dir: str | Path, top_k: int = 5) -> list[dict]:
    root = Path(memory_dir)
    if not root.is_dir():
        return []
    paths = []
    for path in root.rglob("*.md"):
        if path.name == "MEMORY.md":
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError as exc:
            logger.error("memdir memory stat failed path=%s error=%s", path, exc)
            raise RuntimeError(f"memory stat failed: {path}: {exc}") from exc
        paths.append((path, mtime))
    paths.sort(key=lambda item: (-item[1], str(item[0].relative_to(root))))
    paths = paths[:200]
    candidates = []
    for path, mtime in paths:
        try:
            text = path.read_text(encoding="utf-8")
            description = ""
            body = text
            match = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.DOTALL)
            if match:
                body = text[match.end() :]
                frontmatter = yaml.safe_load(match.group(1)) or {}
                if isinstance(frontmatter, dict):
                    description = str(frontmatter.get("description", "") or "")
            candidates.append(
                {
                    "path": path,
                    "filename": str(path.relative_to(root)),
                    "description": description,
                    "body": body.strip(),
                    "mtime": mtime,
                }
            )
        except (OSError, UnicodeDecodeError, yaml.YAMLError, TypeError, ValueError) as exc:
            logger.error("memdir memory read failed path=%s error=%s", path, exc)
            raise RuntimeError(f"memory read failed: {path}: {exc}") from exc
    query_terms = set(re.findall(r"[\w-]+", query.lower()))
    ranked = []
    for candidate in candidates:
        haystack = f"{candidate['filename']} {candidate['description']} {candidate['body']}".lower()
        terms = set(re.findall(r"[\w-]+", haystack))
        lexical = len(query_terms & terms) / len(query_terms) if query_terms else 1.0
        score = MemoryEngine.decay_score(lexical, candidate["mtime"])
        if score > 0:
            ranked.append((score, candidate))
    ranked.sort(key=lambda item: (-item[0], item[1]["filename"]))
    entries = []
    for score, candidate in ranked[:top_k]:
        entries.append(
            {
                "id": candidate["path"].stem,
                "path": str(candidate["path"]),
                "content": candidate["body"],
                "description": candidate["description"],
                "score": score,
                "mtime_ms": int(candidate["mtime"] * 1000),
            }
        )
    logger.info(
        "memdir findRelevantMemories query_len=%d candidates=%d selected=%d",
        len(query),
        len(candidates),
        len(entries),
    )
    return entries


class PersistentAgentStore:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root else studio_home() / "agents"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.db"
        with _connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_registry (
                    id TEXT PRIMARY KEY,
                    definition_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
        logger.info("persistent agent store ready root=%s", self.root)

    def agent_dir(self, agent_id: str) -> Path:
        return self.root / _valid_id(agent_id)

    def _write_agent_md(self, path: Path, content: str) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)

    def _agent_md(self, definition: dict) -> str:
        if definition.get("agent_md"):
            return str(definition["agent_md"])
        metadata = {
            key: value
            for key, value in definition.items()
            if key not in {"agent_md", "persona"}
        }
        metadata.setdefault("name", definition.get("name") or definition["id"])
        if definition.get("persona") and not definition.get("description"):
            metadata["description"] = definition["persona"]
        body = str(definition.get("persona") or definition.get("prompt") or "")
        return f"---\n{yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True)}---\n\n{body}\n"

    def register(self, definition: dict) -> dict:
        if not isinstance(definition, dict):
            raise ValueError("definition must be an object")
        definition = dict(definition)
        agent_id = _valid_id(definition.get("id") or definition.get("name"))
        name = str(definition.get("name") or agent_id).strip()
        if not name:
            raise ValueError("name required")
        definition["id"] = agent_id
        definition["name"] = name
        definition.setdefault("persona", definition.get("prompt") or definition.get("system_prompt") or "")
        definition.setdefault("budget", {})
        definition.setdefault("skills", [])
        parsed = AgentDefinition.from_dict({**definition, "name": agent_id})
        definition["skills"] = parsed.skills
        directory = self.agent_dir(agent_id)
        previous = self.get(agent_id, required=False)
        if previous:
            for key, value in previous["definition"].items():
                definition.setdefault(key, value)
            if not definition.get("persona"):
                definition["persona"] = previous["definition"].get("persona", "")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "memory").mkdir(exist_ok=True)
        (directory / "skills").mkdir(exist_ok=True)
        memory_index = directory / "MEMORY.md"
        if not memory_index.exists():
            memory_index.write_text("# Memory Index\n", encoding="utf-8")
        self._write_agent_md(directory / "AGENT.md", self._agent_md(definition))
        try:
            with _connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO agent_registry (id, definition_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        definition_json = excluded.definition_json,
                        updated_at = excluded.updated_at
                    """,
                    (agent_id, json.dumps(definition, ensure_ascii=False), time.time()),
                )
        except Exception:
            if previous is None:
                self._remove_dir(directory)
            else:
                self._write_agent_md(directory / "AGENT.md", previous["agent_md"])
            raise
        logger.info("agents.register id=%s skills=%d", agent_id, len(definition["skills"]))
        return self.get(agent_id)

    def get(self, agent_id: str, required: bool = True) -> dict | None:
        agent_id = _valid_id(agent_id)
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT definition_json FROM agent_registry WHERE id = ?", (agent_id,)
            ).fetchone()
        if row is None:
            if required:
                raise KeyError(f"agent not found: {agent_id}")
            return None
        definition = json.loads(row["definition_json"])
        path = self.agent_dir(agent_id) / "AGENT.md"
        if not path.is_file():
            raise RuntimeError(f"agent AGENT.md missing: {path}")
        return {
            **definition,
            "definition": definition,
            "agent_md": path.read_text(encoding="utf-8"),
            "path": str(self.agent_dir(agent_id)),
        }

    def list(self) -> list[dict]:
        with _connect(self.db_path) as conn:
            rows = conn.execute("SELECT id FROM agent_registry ORDER BY id").fetchall()
        agents = []
        for row in rows:
            agent = self.get(row["id"])
            agents.append({key: value for key, value in agent.items() if key != "agent_md"})
        return agents

    def _remove_dir(self, directory: Path) -> None:
        if directory.exists():
            shutil.rmtree(directory)

    def unregister(self, agent_id: str, index_store=None) -> None:
        self.get(agent_id)
        directory = self.agent_dir(agent_id)
        trash = self.root / f".{agent_id}-deleting-{uuid.uuid4().hex[:16]}"
        removed_indexes = []
        os.replace(directory, trash)
        try:
            if index_store is not None:
                for skill_dir in (trash / "skills").iterdir():
                    if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").is_file():
                        continue
                    skill_id = skill_dir.name
                    previous = index_store._read_index(skill_id)
                    if previous:
                        index_store._remove_index(skill_id)
                        removed_indexes.append((skill_id, previous))
            self._remove_dir(trash)
            with _connect(self.db_path) as conn:
                conn.execute("DELETE FROM agent_registry WHERE id = ?", (agent_id,))
        except Exception:
            if not directory.exists() and trash.exists():
                os.replace(trash, directory)
            if index_store is not None:
                for skill_id, previous in removed_indexes:
                    index_store._index_skill(skill_id, previous)
            logger.exception("agents.unregister rollback id=%s", agent_id)
            raise
        logger.info("agents.unregister id=%s", agent_id)

    def append_memory(self, agent_id: str, lesson: str) -> dict:
        self.get(agent_id)
        lesson = str(lesson or "").strip()
        if not lesson:
            raise ValueError("lesson must be non-empty")
        entry_id = f"lesson-{uuid.uuid4().hex[:16]}"
        directory = self.agent_dir(agent_id) / "memory"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{entry_id}.md"
        description = lesson.splitlines()[0][:160]
        frontmatter = yaml.safe_dump(
            {"name": entry_id, "description": description, "type": "feedback"},
            sort_keys=False,
            allow_unicode=True,
        )
        path.write_text(f"---\n{frontmatter}---\n\n{lesson}\n", encoding="utf-8")
        index_path = self.agent_dir(agent_id) / "MEMORY.md"
        previous_index = index_path.read_text(encoding="utf-8")
        try:
            with open(index_path, "a", encoding="utf-8") as fh:
                fh.write(f"- [{entry_id}](memory/{entry_id}.md) — {description}\n")
        except Exception:
            path.unlink(missing_ok=True)
            index_path.write_text(previous_index, encoding="utf-8")
            logger.exception("agents.memory.append rollback id=%s entry=%s", agent_id, entry_id)
            raise
        logger.info("agents.memory.append id=%s entry=%s", agent_id, entry_id)
        return {
            "id": entry_id,
            "path": str(path),
            "content": lesson,
            "description": description,
            "mtime_ms": int(path.stat().st_mtime * 1000),
        }

    def _find_relevant_memories(self, query: str, directory: Path, top_k: int) -> list[dict]:
        return find_relevant_memories(query, directory, top_k)

    def list_memories(self, agent_id: str, query: str, top_k: int) -> list[dict]:
        self.get(agent_id)
        try:
            top_k = int(top_k)
        except (TypeError, ValueError) as e:
            raise ValueError("top_k must be an integer") from e
        if not 1 <= top_k <= 100:
            raise ValueError("top_k must be between 1 and 100")
        return self._find_relevant_memories(str(query or ""), self.agent_dir(agent_id) / "memory", top_k)

    def skill_store(self, agent_id: str):
        from .skills_store import SkillsStore

        self.get(agent_id)
        return SkillsStore(str(self.agent_dir(agent_id) / "skills"), extra_dirs=[])

    def register_skill(self, agent_id: str, skill_md: str, index_store=None) -> dict:
        store = self.skill_store(agent_id)
        target = index_store or store
        return target.register_skill(
            skill_md, source_agent=agent_id, skills_dir=store.skills_dir, index_store=target
        )
