from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

import yaml

from .paths import studio_home

logger = logging.getLogger(__name__)


class SkillValidationError(ValueError):
    pass

DEFAULT_SKILLS_DIR = str(studio_home() / "skills")
DEFAULT_PLUGIN_SKILLS_DIR = str(studio_home() / "plugins")
PROJECT_SKILLS_DIRS = (".fusion-agent-studio/skills", ".claude/skills")

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_-]+)\s*\}\}|\{\s*([A-Za-z0-9_-]+)\s*\}")


@dataclass
class SkillMeta:
    name: str
    description: str = ""
    path: str = ""
    version: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    command: str = ""
    output_template: str = ""
    parameters: dict = field(default_factory=dict)
    source: str = ""
    tags: list[str] = field(default_factory=list)
    source_agent: str = ""
    deprecated: bool = False
    deprecation_reason: str = ""
    # #498: AgentSkills trigger surface — {"keywords": [...], "paths": [...]}.
    # Keywords match the user text (case-insensitive substring); paths are
    # fnmatch globs matched against the working-file context.
    triggers: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "path": self.path,
            "version": self.version,
            "allowed_tools": list(self.allowed_tools),
            "command": self.command or f"/{self.name}",
            "output_template": self.output_template,
            "parameters": self.parameters,
            "source": self.source,
            "tags": list(self.tags),
            "source_agent": self.source_agent,
            "deprecated": self.deprecated,
            "deprecation_reason": self.deprecation_reason,
            "triggers": {
                "keywords": list(self.triggers.get("keywords") or []),
                "paths": list(self.triggers.get("paths") or []),
            },
            "extra": self.extra,
        }


def _parse_triggers(data: dict) -> dict:
    # #498: AgentSkills frontmatter accepts several trigger shapes:
    #   triggers: {keywords: [..], paths: [..]}   (OpenHands style)
    #   triggers: [kw1, kw2]                       (bare list = keywords)
    #   triggers: "kw"                             (bare string = one keyword)
    #   keywords: [..] / paths: [..]               (flat keys)
    keywords: list[str] = []
    paths: list[str] = []

    def _extend(target: list[str], value) -> None:
        if value is None:
            return
        if isinstance(value, str):
            target.append(value)
        elif isinstance(value, (list, tuple)):
            target.extend(str(v) for v in value)

    trig = data.get("triggers")
    if isinstance(trig, dict):
        _extend(keywords, trig.get("keywords"))
        _extend(paths, trig.get("paths"))
    else:
        _extend(keywords, trig)
    _extend(keywords, data.get("keywords"))
    _extend(paths, data.get("paths"))
    out = {
        "keywords": [k for k in keywords if str(k).strip()],
        "paths": [p for p in paths if str(p).strip()],
    }
    return out if (out["keywords"] or out["paths"]) else {}


def parse_skill_md(content: str, fallback_name: str = "") -> tuple[SkillMeta, str]:
    # Anthropic SKILL.md format: optional YAML frontmatter + markdown body.
    meta = SkillMeta(name=fallback_name)
    body = content
    m = _FRONTMATTER_RE.match(content)
    if m:
        body = content[m.end() :]
        try:
            data = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError as e:
            if "permissions:" in m.group(1):
                logger.info("skill frontmatter deferred to harness permissions parser: %s", e)
                return meta, body.strip()
            raise SkillValidationError(f"invalid skill frontmatter: {e}") from e
        if isinstance(data, dict):
            meta.name = str(data.get("name", fallback_name))
            meta.description = str(data.get("description", ""))
            meta.version = str(data.get("version", ""))
            tags = data.get("tags") or []
            if isinstance(tags, str):
                tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
            meta.tags = [str(tag) for tag in tags]
            meta.source_agent = str(data.get("source_agent") or data.get("source-agent") or "")
            meta.deprecated = bool(data.get("deprecated", False))
            meta.deprecation_reason = str(
                data.get("deprecation_reason") or data.get("deprecation-reason") or ""
            )
            at = data.get("allowed-tools") or data.get("allowed_tools") or data.get("tools") or []
            if isinstance(at, str):
                at = [t.strip() for t in at.split(",") if t.strip()]
            meta.allowed_tools = [str(t) for t in at]
            command = data.get("command") or data.get("slash") or ""
            meta.command = str(command) if command else ""
            if meta.command and not meta.command.startswith("/"):
                meta.command = f"/{meta.command}"
            template = data.get("output-template") or data.get("output_template") or ""
            meta.output_template = str(template)
            params = data.get("parameters") or data.get("arguments") or {}
            meta.parameters = params if isinstance(params, dict) else {}
            # #498: AgentSkills trigger surface (keywords + path globs)
            meta.triggers = _parse_triggers(data)
            known = {
                "name",
                "description",
                "version",
                "allowed-tools",
                "allowed_tools",
                "tools",
                "command",
                "slash",
                "output-template",
                "output_template",
                "parameters",
                "arguments",
                "triggers",
                "keywords",
                "paths",
                "tags",
                "source_agent",
                "source-agent",
                "deprecated",
                "deprecation_reason",
                "deprecation-reason",
            }
            meta.extra = {k: v for k, v in data.items() if k not in known}
    if not meta.name:
        meta.name = fallback_name
    return meta, body.strip()


def _schema_properties(meta: SkillMeta) -> dict:
    props = (meta.parameters or {}).get("properties")
    return props if isinstance(props, dict) else {}


def _schema_required(meta: SkillMeta) -> list[str]:
    schema = meta.parameters or {}
    required = schema.get("required") or []
    if isinstance(required, str):
        required = [required]
    out = [str(r) for r in required]
    for key, spec in _schema_properties(meta).items():
        if isinstance(spec, dict) and spec.get("required") and key not in out:
            out.append(key)
    return out


def validate_skill_params(meta: SkillMeta, params: dict) -> tuple[dict, list[str]]:
    props = _schema_properties(meta)
    cleaned: dict = {}
    for key, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        default = spec.get("default")
        value = params.get(key, default)
        if value is None or value == "":
            continue
        kind = str(spec.get("type", "") or "")
        if kind == "integer":
            try:
                value = int(value)
            except (TypeError, ValueError):
                return cleaned, [f"{key} must be an integer"]
        elif kind == "number":
            try:
                value = float(value)
            except (TypeError, ValueError):
                return cleaned, [f"{key} must be a number"]
        elif kind == "boolean":
            if isinstance(value, str):
                value = value.strip().lower() in ("1", "true", "yes", "on")
            else:
                value = bool(value)
        elif kind == "array" and isinstance(value, str):
            value = [v.strip() for v in value.split(",") if v.strip()]
        enum = spec.get("enum")
        if isinstance(enum, list) and enum and value not in enum:
            return cleaned, [f"{key} must be one of: {', '.join(str(e) for e in enum)}"]
        cleaned[key] = value
    errors = [f"{key} is required" for key in _schema_required(meta) if not cleaned.get(key)]
    return cleaned, errors


def render_skill_prompt(body: str, params: dict, output_template: str = "") -> str:
    def _sub(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        if key not in params:
            return match.group(0)
        return str(params[key])

    rendered = _PLACEHOLDER_RE.sub(_sub, body)
    if "$ARGUMENTS" in rendered:
        rendered = rendered.replace("$ARGUMENTS", " ".join(str(v) for v in params.values()))
    if output_template.strip():
        rendered = f"{rendered.rstrip()}\n\n## Output format\n\n{output_template.strip()}"
    return rendered


class SkillsStore:
    def __init__(
        self,
        skills_dir: str | None = None,
        project_dir: str = "",
        extra_dirs: list[str] | None = None,
    ):
        resolved_dir = skills_dir or str(studio_home() / "skills")
        self.skills_dir = Path(resolved_dir)
        self.project_dir = Path(project_dir) if project_dir else None
        # #498: SKILL.md dirs beyond user/project — plugin dir ships
        # AgentSkills-format skills alongside native plugins.
        self.extra_dirs = [Path(d) for d in (extra_dirs or [])]
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.skills_dir / "index.db"
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_registry (
                    skill_id TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
        self._rebuild_index()
        logger.info(
            "SkillsStore init user_dir=%s project_dir=%s extra_dirs=%s",
            self.skills_dir,
            self.project_dir or "-",
            [str(d) for d in self.extra_dirs],
        )

    def _connect(self):
        from contextlib import contextmanager

        @contextmanager
        def connection():
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                yield conn
                conn.commit()
            finally:
                conn.close()

        return connection()

    def _read_index(self, skill_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM skill_registry WHERE skill_id = ?", (skill_id,)
            ).fetchone()
        return json.loads(row["metadata_json"]) if row else {}

    def _index_skill(self, skill_id: str, metadata: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO skill_registry (skill_id, path, metadata_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(skill_id) DO UPDATE SET
                    path = excluded.path,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    skill_id,
                    str(metadata.get("path", "")),
                    json.dumps(metadata, ensure_ascii=False),
                    time.time(),
                ),
            )

    def _remove_index(self, skill_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM skill_registry WHERE skill_id = ?", (skill_id,))

    def _rebuild_index(self) -> None:
        for directory in sorted(self.skills_dir.iterdir()):
            if not directory.is_dir() or not (directory / "SKILL.md").is_file():
                continue
            meta, _ = parse_skill_md(
                (directory / "SKILL.md").read_text(encoding="utf-8"), directory.name
            )
            meta.path = str(directory / "SKILL.md")
            meta.source = meta.source or "user"
            previous = self._read_index(meta.name)
            for key in ("source_agent", "deprecated", "deprecation_reason"):
                if previous.get(key):
                    setattr(meta, key, previous[key])
            self._index_skill(meta.name, meta.to_dict())

    def _global_skill(self, row: dict) -> dict:
        return {"skill_id": row["name"], **row}

    def search_skills(self, query: str = "", tags: list[str] | str | None = None) -> list[dict]:
        if isinstance(tags, str):
            tags = [tags]
        required = {str(tag).lower() for tag in (tags or [])}
        query_lower = str(query or "").strip().lower()
        with self._connect() as conn:
            indexed = [
                json.loads(row["metadata_json"])
                for row in conn.execute("SELECT metadata_json FROM skill_registry").fetchall()
            ]
        merged = {row["name"]: row for row in self.list_skills()}
        merged.update({row["name"]: row for row in indexed})
        out = []
        for name in sorted(merged):
            row = merged[name]
            if not Path(row["path"]).is_file():
                continue
            tags_lower = {str(tag).lower() for tag in row.get("tags") or []}
            if not required.issubset(tags_lower):
                continue
            if query_lower and query_lower not in " ".join(
                [row["name"], row.get("description", ""), " ".join(row.get("tags") or [])]
            ).lower():
                continue
            out.append(self._global_skill(row))
        return out

    def register_skill(
        self, skill_md: str, source_agent: str = "", skills_dir: Path | None = None, index_store=None
    ) -> dict:
        if not isinstance(skill_md, str) or not skill_md.strip():
            raise ValueError("skill_md must be non-empty")
        meta, _ = parse_skill_md(skill_md)
        if not meta.name:
            raise ValueError("skill_md requires a frontmatter name")
        path = self._skill_path(meta.name, skills_dir)
        index = index_store or self
        previous_index = index._read_index(meta.name)
        owner = str(previous_index.get("source_agent", "") or "")
        if previous_index and owner != source_agent:
            raise ValueError(f"skill already registered: {meta.name}")
        if previous_index and Path(previous_index.get("path", "")).resolve() != path.resolve():
            raise ValueError(f"skill already registered at another path: {meta.name}")
        previous_content = path.read_text(encoding="utf-8") if path.exists() else ""
        created_dir = not path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(skill_md if skill_md.endswith("\n") else skill_md + "\n", encoding="utf-8")
        try:
            loaded = SkillsStore(str(path.parent.parent), extra_dirs=[]).load_skill(meta.name)
            if loaded is None:
                raise RuntimeError(f"skill was not readable after registration: {meta.name}")
            metadata = dict(loaded["meta"])
            if source_agent:
                metadata["source_agent"] = str(source_agent)
            index._index_skill(meta.name, metadata)
        except Exception:
            if previous_content:
                path.write_text(previous_content, encoding="utf-8")
            elif created_dir:
                shutil.rmtree(path.parent)
            elif path.exists():
                path.unlink()
            if previous_index:
                index._index_skill(meta.name, previous_index)
            else:
                index._remove_index(meta.name)
            raise
        logger.info("skills.register id=%s source_agent=%s", meta.name, source_agent or "-")
        return index._global_skill(index._read_index(meta.name))

    def get_skill(self, skill_id: str) -> dict | None:
        if not re.match(r"^[A-Za-z0-9_-]+$", str(skill_id or "")):
            return None
        indexed = self._read_index(skill_id)
        if indexed and Path(indexed["path"]).is_file():
            path = Path(indexed["path"])
            return {"skill_id": skill_id, "meta": indexed, "skill_md": path.read_text(encoding="utf-8")}
        for discovered in self.list_skills():
            if discovered["name"] != skill_id:
                continue
            self._index_skill(skill_id, discovered)
            return {
                "skill_id": skill_id,
                "meta": discovered,
                "skill_md": Path(discovered["path"]).read_text(encoding="utf-8"),
            }
        return None

    def deprecate_skill(self, skill_id: str, reason: str) -> dict:
        reason = str(reason or "").strip()
        if not reason:
            raise ValueError("reason must be non-empty")
        skill = self.get_skill(skill_id)
        if skill is None:
            raise KeyError(f"skill not found: {skill_id}")
        content = skill["skill_md"]
        match = _FRONTMATTER_RE.match(content)
        if match:
            data = yaml.safe_load(match.group(1)) or {}
            body = content[match.end() :]
        else:
            data = {"name": skill_id}
            body = content
        data["deprecated"] = True
        data["deprecation_reason"] = reason
        updated = f"---\n{yaml.safe_dump(data, sort_keys=False, allow_unicode=True)}---\n\n{body.lstrip()}"
        path = Path(skill["meta"]["path"])
        path.write_text(updated, encoding="utf-8")
        metadata = dict(skill["meta"])
        metadata.update({"deprecated": True, "deprecation_reason": reason})
        try:
            self._index_skill(skill_id, metadata)
        except Exception:
            path.write_text(content, encoding="utf-8")
            logger.exception("skills.deprecate index failed id=%s; file restored", skill_id)
            raise
        logger.info("skills.deprecate id=%s reason_len=%d", skill_id, len(reason))
        return self._global_skill(self._read_index(skill_id))

    @classmethod
    def with_project_dirs(
        cls,
        skills_dir: str | None = None,
        project_root: str = "",
        extra_dirs: list[str] | None = None,
    ) -> SkillsStore:
        root = Path(project_root or Path.cwd())
        project_dir = next(
            (str(root / rel) for rel in PROJECT_SKILLS_DIRS if (root / rel).is_dir()),
            "",
        )
        return cls(
            skills_dir=skills_dir or str(studio_home() / "skills"),
            project_dir=project_dir,
            extra_dirs=(
                extra_dirs
                if extra_dirs is not None
                else [DEFAULT_PLUGIN_SKILLS_DIR]
                if DEFAULT_PLUGIN_SKILLS_DIR
                != str(Path.home() / ".fusion-agent-studio" / "plugins")
                else [str(studio_home() / "plugins")]
            ),
        )

    def search_dirs(self) -> list[Path]:
        dirs = [self.skills_dir]
        if self.project_dir is not None:
            dirs.append(self.project_dir)
        dirs.extend(self.extra_dirs)
        return dirs

    def match_skills(self, text: str = "", path: str = "") -> list[dict]:
        # #498: keyword (case-insensitive substring) + path-glob (fnmatch)
        # trigger matching over every discoverable skill.
        text_l = (text or "").lower()
        path_str = str(path or "")
        matched: list[dict] = []
        for row in self.list_skills():
            trig = row.get("triggers") or {}
            keywords = [str(k).lower() for k in (trig.get("keywords") or [])]
            paths = [str(p) for p in (trig.get("paths") or [])]
            hit = False
            if text_l and any(k and k in text_l for k in keywords):
                hit = True
            if path_str and any(fnmatch(path_str, p) for p in paths):
                hit = True
            if hit:
                matched.append(row)
        logger.info(
            "match_skills text_len=%d path=%s matched=%s",
            len(text_l),
            path_str or "-",
            [m["name"] for m in matched],
        )
        return matched

    def _skill_path(self, name: str, root: Path | None = None) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(name or "")):
            raise ValueError(f"invalid skill name: {name!r}")
        base = (root or self.skills_dir).resolve()
        path = base / name / "SKILL.md"
        if path.parent.parent != base:
            raise ValueError(f"invalid skill name: {name!r}")
        return path

    def _resolve(self, name: str) -> Path | None:
        if not re.match(r"^[A-Za-z0-9_-]+$", name):
            return None
        for base in reversed(self.search_dirs()):
            candidate = base / name / "SKILL.md"
            if candidate.exists():
                return candidate
        # #498: stock drop-ins may carry a frontmatter name different from
        # the directory — resolve via the discovered frontmatter names too.
        for row in self.list_skills():
            if row["name"] == name and row.get("path"):
                return Path(row["path"])
        return None

    # Progressive disclosure: list returns metadata only, never bodies.
    def list_skills(self) -> list[dict]:
        merged: dict[str, dict] = {}
        for base in self.search_dirs():
            if not base.exists():
                continue
            for d in sorted(base.iterdir()):
                if not d.is_dir():
                    continue
                skill_md = d / "SKILL.md"
                if not skill_md.exists():
                    continue
                try:
                    meta, _ = parse_skill_md(skill_md.read_text(encoding="utf-8"), d.name)
                except (OSError, UnicodeDecodeError) as e:
                    logger.warning("skill read failed %s: %s", d.name, e)
                    continue
                meta.path = str(skill_md)
                if meta.name == d.name or not meta.name:
                    meta.name = d.name
                meta.source = "user" if base == self.skills_dir else base.name
                if base == self.skills_dir:
                    indexed = self._read_index(meta.name)
                    for key in ("source_agent", "deprecated", "deprecation_reason"):
                        if indexed.get(key):
                            setattr(meta, key, indexed[key])
                    self._index_skill(meta.name, meta.to_dict())
                merged[meta.name] = meta.to_dict()
        return [merged[k] for k in sorted(merged)]

    def has_skill(self, name: str) -> bool:
        return self._resolve(name) is not None

    def load_skill(self, name: str) -> dict | None:
        # On-demand body load (progressive disclosure step 2).
        p = self._resolve(name)
        if p is None:
            return None
        try:
            meta, body = parse_skill_md(p.read_text(encoding="utf-8"), name)
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("skill load failed %s: %s", name, e)
            return None
        meta.path = str(p)
        meta.source = "user" if p.parent.parent == self.skills_dir else p.parent.parent.name
        indexed = self._read_index(name)
        for key in ("source_agent", "deprecated", "deprecation_reason"):
            if indexed.get(key):
                setattr(meta, key, indexed[key])
        return {"meta": meta.to_dict(), "body": body}

    def commands(self) -> list[dict]:
        out = []
        for row in self.list_skills():
            out.append(
                {
                    "command": row.get("command") or f"/{row['name']}",
                    "name": row["name"],
                    "description": row.get("description", ""),
                    "parameters": row.get("parameters") or {},
                    "tools": row.get("allowed_tools") or [],
                    "source": row.get("source", ""),
                }
            )
        return out

    def invoke_skill(self, name: str, params: dict | None = None) -> dict:
        loaded = self.load_skill(name)
        if loaded is None:
            return {"ok": False, "error": f"skill not found: {name}", "errors": []}
        meta_dict = loaded["meta"]
        meta = SkillMeta(
            name=meta_dict["name"],
            parameters=meta_dict.get("parameters") or {},
            output_template=meta_dict.get("output_template", ""),
            allowed_tools=list(meta_dict.get("allowed_tools") or []),
        )
        cleaned, errors = validate_skill_params(meta, params or {})
        if errors:
            logger.warning("skill invoke validation failed name=%s errors=%s", name, errors)
            return {"ok": False, "error": "invalid parameters", "errors": errors, "params": cleaned}
        prompt = render_skill_prompt(loaded["body"], cleaned, meta.output_template)
        logger.info(
            "skill invoked name=%s params=%s prompt_len=%d",
            name,
            sorted(cleaned),
            len(prompt),
        )
        return {
            "ok": True,
            "name": name,
            "params": cleaned,
            "tools": list(meta.allowed_tools),
            "prompt": prompt,
            "errors": [],
        }

    def install_skill(self, name: str, content: str) -> dict:
        p = self._skill_path(name)
        meta, _ = parse_skill_md(content, name)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", meta.name):
            raise ValueError(f"invalid skill name: {meta.name!r}")
        meta.path = str(p)
        meta.source = "user"
        previous = self._read_index(meta.name)
        if previous and Path(previous.get("path", "")).resolve() != p.resolve():
            raise ValueError(f"skill already registered at another path: {meta.name}")
        previous_content = p.read_text(encoding="utf-8") if p.exists() else ""
        if previous:
            previous_content = Path(previous["path"]).read_text(encoding="utf-8")
        for key in ("source_agent", "deprecated", "deprecation_reason"):
            if previous.get(key):
                setattr(meta, key, previous[key])
        created_dir = not p.parent.exists()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
        try:
            self._index_skill(meta.name, meta.to_dict())
        except Exception:
            if previous_content:
                p.write_text(previous_content, encoding="utf-8")
            elif created_dir:
                shutil.rmtree(p.parent)
            elif p.exists():
                p.unlink()
            raise
        logger.info("skill installed name=%s path=%s", name, p)
        return {"name": name, "path": str(p)}

    def uninstall_skill(self, name: str) -> bool:
        try:
            d = self._skill_path(name).parent
        except ValueError as e:
            logger.warning("uninstall_skill rejected: %s", e)
            return False
        if not d.exists():
            return False
        path = d / "SKILL.md"
        content = path.read_text(encoding="utf-8") if path.is_file() else ""
        shutil.rmtree(d)
        try:
            self._remove_index(name)
        except Exception:
            d.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            logger.exception("skills.uninstall index failed name=%s; file restored", name)
            raise
        logger.info("skill uninstalled name=%s", name)
        return True
