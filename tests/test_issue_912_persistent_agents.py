from __future__ import annotations

import builtins
import json
import os
import sqlite3
from pathlib import Path

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.skills_store import SkillsStore
from tests.test_issue_707_teams_dispatcher import _run

SKILL_MD = """---
name: incident-review
description: Review incidents and record actionable lessons
tags: [operations, review]
source: fusion-memory
version: 1
---

# Incident review

Check the timeline before proposing a fix.
"""

AGENT_DEFINITION = {
    "id": "incident-helper",
    "name": "Incident Helper",
    "persona": "You investigate incidents carefully.",
    "model": "test-model",
    "budget": {"max_tokens": 50000},
    "skills": ["incident-review"],
}


async def _rpc(daemon, method, params=None):
    handler = daemon._get_handler(method)
    assert handler is not None, f"No production handler for {method}"
    return await _run(daemon, method, params or {})


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "studio-home"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(root))
    monkeypatch.setenv("FUSION_STUDIO_HOME", str(root))
    return root


def _daemon(tmp_path, name="daemon"):
    return DaemonServer(
        socket_path=str(tmp_path / f"{name}.sock"),
        store_path=str(tmp_path / f"{name}.db"),
        ws_port=0,
        cluster_port=0,
        http_port=0,
    )


async def test_agents_register_get_and_restart_persistence(home, tmp_path):
    daemon = _daemon(tmp_path, "first")
    result = await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    assert result["status"] == "ok"
    assert result["agent"]["id"] == "incident-helper"
    assert result["agent"]["persona"] == AGENT_DEFINITION["persona"]
    assert result["agent"]["budget"] == AGENT_DEFINITION["budget"]
    assert (home / "agents" / "incident-helper" / "AGENT.md").is_file()
    assert (home / "agents" / "incident-helper" / "MEMORY.md").is_file()
    assert (home / "agents" / "incident-helper" / "memory").is_dir()
    assert (home / "agents" / "incident-helper" / "skills").is_dir()

    listed = await _rpc(daemon, "agents.list")
    assert listed["status"] == "ok"
    assert [agent["id"] for agent in listed["agents"]] == ["incident-helper"]
    assert "AGENT.md" not in listed["agents"][0]

    restarted = _daemon(tmp_path, "second")
    persisted = await _rpc(restarted, "agents.list")
    assert [agent["id"] for agent in persisted["agents"]] == ["incident-helper"]
    got = await _rpc(restarted, "agents.get", {"id": "incident-helper"})
    assert got["status"] == "ok"
    assert got["agent"]["definition"]["persona"] == AGENT_DEFINITION["persona"]
    assert "You investigate incidents carefully." in got["agent"]["agent_md"]

    db_path = home / "agents" / "index.db"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT definition_json FROM agent_registry WHERE id = ?",
            ("incident-helper",),
        ).fetchone()
    assert row is not None
    assert json.loads(row[0])["budget"] == AGENT_DEFINITION["budget"]


async def test_agents_register_updates_without_erasing_memories_or_skills(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    appended = await _rpc(
        daemon,
        "agents.memory.append",
        {"id": "incident-helper", "lesson": "Always check the gateway timeline first."},
    )
    assert appended["status"] == "ok"
    registered = await _rpc(
        daemon,
        "agents.skills.register",
        {"id": "incident-helper", "skill_md": SKILL_MD},
    )
    assert registered["status"] == "ok"
    updated = {**AGENT_DEFINITION, "model": "updated-model"}
    await _rpc(daemon, "agents.register", {"definition": updated})

    assert any((home / "agents" / "incident-helper" / "memory").glob("*.md"))
    assert (home / "agents" / "incident-helper" / "skills" / "incident-review" / "SKILL.md").is_file()
    memories = await _rpc(
        daemon,
        "agents.memory.list",
        {"id": "incident-helper", "query": "gateway timeline", "top_k": 3},
    )
    assert memories["status"] == "ok"
    assert memories["entries"][0]["content"] == "Always check the gateway timeline first."
    assert memories["entries"][0]["path"].endswith(".md")
    skills = await _rpc(daemon, "agents.skills.list", {"id": "incident-helper"})
    assert skills["status"] == "ok"
    assert [skill["name"] for skill in skills["skills"]] == ["incident-review"]


async def test_agents_memory_roundtrip_and_memory_index(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    first = await _rpc(
        daemon,
        "agents.memory.append",
        {"id": "incident-helper", "lesson": "Check the gateway timeline before retries."},
    )
    second = await _rpc(
        daemon,
        "agents.memory.append",
        {"id": "incident-helper", "lesson": "Keep local deployment credentials out of logs."},
    )
    assert first["entry"]["id"] != second["entry"]["id"]
    assert "timeline" in (home / "agents" / "incident-helper" / "MEMORY.md").read_text()

    found = await _rpc(
        daemon,
        "agents.memory.list",
        {"id": "incident-helper", "query": "credentials logs", "top_k": 1},
    )
    assert len(found["entries"]) == 1
    assert "credentials" in found["entries"][0]["content"]
    restarted = _daemon(tmp_path, "restarted")
    found_again = await _rpc(
        restarted,
        "agents.memory.list",
        {"id": "incident-helper", "query": "gateway timeline", "top_k": 2},
    )
    assert found_again["entries"][0]["content"] == "Check the gateway timeline before retries."


async def test_agents_memory_list_uses_memdir_relevance_contract(home, tmp_path, monkeypatch):
    from agent_runtime import persistent_agents

    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    store = daemon._get_handler("agents.list").__self__._store()
    memory_dir = home / "agents" / "incident-helper" / "memory"
    monkeypatch.setattr(
        store,
        "_find_relevant_memories",
        lambda query, directory, top_k: persistent_agents.find_relevant_memories(
            query, directory, top_k
        ),
    )
    selected = store._find_relevant_memories("gateway timeline", memory_dir, 3)
    assert selected == []
    store.append_memory("incident-helper", "Gateway timeline is the first evidence.")
    selected = store._find_relevant_memories("gateway timeline", memory_dir, 3)
    assert [entry["content"] for entry in selected] == [
        "Gateway timeline is the first evidence."
    ]
    memory_index = (home / "agents" / "incident-helper" / "MEMORY.md").read_text()
    assert "MEMORY.md" not in [
        Path(entry["path"]).name for entry in selected
    ]
    assert "Gateway timeline" in memory_index
    selected = store._find_relevant_memories("gateway timeline", memory_dir, 3)
    assert [entry["content"] for entry in selected] == [
        "Gateway timeline is the first evidence."
    ]


async def test_agents_unregister_removes_only_target(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.register", {"definition": {**AGENT_DEFINITION, "id": "other"}})
    result = await _rpc(daemon, "agents.unregister", {"id": "incident-helper"})
    assert result["status"] == "ok"
    assert result["removed"] is True
    assert not (home / "agents" / "incident-helper").exists()
    restarted = _daemon(tmp_path, "restarted")
    listed = await _rpc(restarted, "agents.list")
    assert [agent["id"] for agent in listed["agents"]] == ["other"]


async def test_agent_skill_registration_is_indexed_in_global_market(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    listed = await _rpc(daemon, "skills.list", {"tags": ["operations"]})
    assert listed["status"] == "ok"
    assert [skill["skill_id"] for skill in listed["skills"]] == ["incident-review"]
    assert listed["skills"][0]["source_agent"] == "incident-helper"
    assert listed["skills"][0]["tags"] == ["operations", "review"]
    got = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert got["status"] == "ok"
    assert got["skill"]["skill_md"] == SKILL_MD


async def test_global_skills_query_tags_and_deprecation_survive_restart(home, tmp_path):
    daemon = _daemon(tmp_path)
    registered = await _rpc(
        daemon,
        "skills.register",
        {"skill_md": SKILL_MD, "source_agent": "incident-helper"},
    )
    assert registered["status"] == "ok"
    assert registered["skill"]["skill_id"] == "incident-review"
    assert registered["skill"]["path"] == str(
        (home / "skills" / "incident-review" / "SKILL.md").resolve()
    )
    assert (home / "skills" / "index.db").is_file()

    by_query = await _rpc(daemon, "skills.list", {"query": "actionable lessons"})
    assert len(by_query["skills"]) == 1
    assert await _rpc(daemon, "skills.list", {"query": "unmatched"}) == {
        "status": "ok",
        "skills": [],
        "count": 0,
    }
    assert await _rpc(daemon, "skills.list", {"tags": ["missing"]}) == {
        "status": "ok",
        "skills": [],
        "count": 0,
    }
    deprecated = await _rpc(
        daemon,
        "skills.deprecate",
        {"skill_id": "incident-review", "reason": "Superseded by a safer runbook"},
    )
    assert deprecated["status"] == "ok"
    assert deprecated["skill"]["deprecated"] is True
    assert deprecated["skill"]["deprecation_reason"] == "Superseded by a safer runbook"
    restarted = _daemon(tmp_path, "restarted")
    listed = await _rpc(restarted, "skills.list", {})
    assert listed["skills"][0]["deprecated"] is True
    loaded = SkillsStore(str(home / "skills")).load_skill("incident-review")
    assert loaded["meta"]["deprecated"] is True
    assert loaded["meta"]["deprecation_reason"] == "Superseded by a safer runbook"


async def test_skills_list_preserves_project_and_plugin_discovery(home, tmp_path):
    daemon = _daemon(tmp_path)
    dispatcher = daemon._get_handler("skills.list").__self__
    store = dispatcher._store()
    project = tmp_path / "project-skills"
    plugin = tmp_path / "plugin-skills"
    store.project_dir = project
    store.extra_dirs = [plugin]
    for root, name in ((project, "project-skill"), (plugin, "plugin-skill")):
        path = root / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: Discovered {name}\n---\nBody\n")
    listed = await _rpc(daemon, "skills.list", {})
    assert {row["skill_id"] for row in listed["skills"]} == {"project-skill", "plugin-skill"}


async def test_skills_existing_install_load_and_compat_contract_remains(home, tmp_path):
    daemon = _daemon(tmp_path)
    installed = await _rpc(
        daemon,
        "skills.install",
        {"name": "incident-review", "content": SKILL_MD},
    )
    assert installed["status"] == "ok"
    listed = await _rpc(daemon, "skills.list", {"tags": ["operations"]})
    assert [skill["name"] for skill in listed["skills"]] == ["incident-review"]
    loaded = await _rpc(daemon, "skills.load", {"name": "incident-review"})
    assert loaded["status"] == "ok"
    assert loaded["skill"]["meta"]["tags"] == ["operations", "review"]


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("agents.get", {}),
        ("agents.get", {"id": "missing"}),
        ("agents.register", {"definition": {"id": "../outside"}}),
        ("agents.register", {"definition": "not-an-object"}),
        ("agents.unregister", {"id": "missing"}),
        ("agents.memory.append", {"id": "missing", "lesson": "test"}),
        ("agents.memory.append", {"id": "incident-helper", "lesson": ""}),
        ("agents.memory.list", {"id": "incident-helper", "query": "x", "top_k": 0}),
        ("agents.skills.list", {"id": "missing"}),
        ("agents.skills.register", {"id": "missing", "skill_md": SKILL_MD}),
        ("skills.get", {"skill_id": "missing"}),
        ("skills.register", {"skill_md": "No frontmatter name"}),
        ("skills.deprecate", {"skill_id": "missing", "reason": "obsolete"}),
        ("skills.deprecate", {"skill_id": "incident-review", "reason": ""}),
    ],
)
async def test_fail_visible_errors(method, params, home, tmp_path):
    daemon = _daemon(tmp_path)
    result = await _rpc(daemon, method, params)
    assert result["status"] == "error"
    assert result["code"]
    assert result["message"]
    assert not (tmp_path / "outside").exists()


async def test_fail_visible_storage_error_does_not_claim_registration(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    dispatcher = daemon._get_handler("agents.list").__self__
    store = dispatcher._store()

    def fail_write(path, content):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_write_agent_md", fail_write)
    result = await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    assert "disk full" in result["message"]
    missing = await _rpc(daemon, "agents.get", {"id": "incident-helper"})
    assert missing["status"] == "error"
    assert missing["code"] == "agents_not_found"


async def test_fail_visible_memory_parse_error(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    memory_path = home / "agents" / "incident-helper" / "memory" / "broken.md"
    memory_path.write_text("---\nname: [unterminated\n---\ninvalid", encoding="utf-8")
    result = await _rpc(daemon, "agents.memory.list", {"id": "incident-helper", "query": "x"})
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    assert result["message"]


async def test_skills_different_frontmatter_name_survives_restart(home, tmp_path):
    daemon = _daemon(tmp_path)
    skill_md = "---\nname: incident-review\ndescription: Review incidents\n---\nBody\n"
    await _rpc(
        daemon,
        "skills.install",
        {"name": "stock-directory", "content": skill_md},
    )
    listed = await _rpc(daemon, "skills.list", {"query": "incident"})
    assert [row["skill_id"] for row in listed["skills"]] == ["incident-review"]
    restarted = _daemon(tmp_path, "restarted")
    got = await _rpc(restarted, "skills.get", {"skill_id": "incident-review"})
    assert got["status"] == "ok"
    assert got["skill"]["skill_md"] == skill_md
    assert got["skill"]["meta"]["path"].endswith("stock-directory/SKILL.md")


async def test_skills_uninstall_removes_global_index(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    deleted = await _rpc(daemon, "skills.delete", {"name": "incident-review"})
    assert deleted["status"] == "ok"
    assert await _rpc(daemon, "skills.list", {}) == {
        "status": "ok",
        "skills": [],
        "count": 0,
    }
    missing = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert missing["status"] == "error"


async def test_agents_unregister_removes_global_skill_index(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    await _rpc(daemon, "agents.unregister", {"id": "incident-helper"})
    assert await _rpc(daemon, "skills.list", {}) == {
        "status": "ok",
        "skills": [],
        "count": 0,
    }
    missing = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert missing["status"] == "error"


async def test_skill_deprecation_index_failure_rolls_back_file(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    dispatcher = daemon._get_handler("skills.list").__self__
    store = dispatcher._store()

    def fail_index(skill_id, metadata):
        raise sqlite3.OperationalError("index unavailable")

    monkeypatch.setattr(store, "_index_skill", fail_index)
    result = await _rpc(
        daemon, "skills.deprecate", {"skill_id": "incident-review", "reason": "obsolete"}
    )
    assert result["status"] == "error"
    assert result["code"] == "skills_persistence_failed"
    monkeypatch.undo()
    current = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert current["skill"]["skill_md"] == SKILL_MD
    assert current["skill"]["meta"]["deprecated"] is False


@pytest.mark.parametrize("skill_id", ["../incident-helper/existing", "bad/name"])
async def test_agent_skill_rejects_traversal_without_deleting_existing_dirs(
    skill_id, home, tmp_path
):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    existing = home / "agents" / "incident-helper" / "existing"
    existing.mkdir(parents=True)
    marker = existing / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    traversal = SKILL_MD.replace("name: incident-review", f"name: {skill_id}")
    result = await _rpc(
        daemon,
        "agents.skills.register",
        {"id": "incident-helper", "skill_md": traversal},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_invalid_params"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (home / "outside").exists()


async def test_global_and_agent_skill_id_conflict_fails_without_overwrite(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    before = (home / "skills" / "incident-review" / "SKILL.md").read_text(encoding="utf-8")
    result = await _rpc(
        daemon,
        "agents.skills.register",
        {"id": "incident-helper", "skill_md": SKILL_MD.replace("Review incidents", "Private")},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_invalid_params"
    assert "already registered" in result["message"]
    assert (home / "skills" / "incident-review" / "SKILL.md").read_text(encoding="utf-8") == before
    restarted = _daemon(tmp_path, "restarted")
    got = await _rpc(restarted, "skills.get", {"skill_id": "incident-review"})
    assert got["skill"]["meta"]["description"] == "Review incidents and record actionable lessons"


async def test_skills_install_preserves_frontmatter_identity_in_index(home, tmp_path):
    daemon = _daemon(tmp_path)
    skill_md = "---\nname: incident-review\ndescription: Review incidents\n---\nBody\n"
    await _rpc(
        daemon,
        "skills.install",
        {"name": "stock-directory", "content": skill_md},
    )
    listed = await _rpc(daemon, "skills.list", {"query": "incident"})
    assert [row["skill_id"] for row in listed["skills"]] == ["incident-review"]
    restarted = _daemon(tmp_path, "restarted")
    got = await _rpc(restarted, "skills.get", {"skill_id": "incident-review"})
    assert got["status"] == "ok"
    assert got["skill"]["skill_md"] == skill_md
    assert got["skill"]["meta"]["path"].endswith("stock-directory/SKILL.md")


async def test_legacy_install_rejects_registered_agent_skill(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    skill_path = home / "agents" / "incident-helper" / "skills" / "incident-review" / "SKILL.md"
    before = skill_path.read_text(encoding="utf-8")
    result = await _rpc(
        daemon,
        "skills.install",
        {"name": "incident-review", "content": SKILL_MD.replace("Review incidents", "Overwritten")},
    )
    assert result["status"] == "error"
    assert "already registered" in result["message"]
    assert skill_path.read_text(encoding="utf-8") == before
    assert not (home / "skills" / "incident-review").exists()


async def test_skills_uninstall_rejects_registered_agent_skill(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    skill_path = home / "agents" / "incident-helper" / "skills" / "incident-review" / "SKILL.md"
    result = await _rpc(daemon, "skills.delete", {"name": "incident-review"})
    assert result["status"] == "error"
    assert skill_path.read_text(encoding="utf-8") == SKILL_MD
    got = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert got["status"] == "ok"


async def test_global_registration_rejects_private_skill_name(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    result = await _rpc(
        daemon,
        "skills.register",
        {"skill_md": SKILL_MD, "source_agent": "incident-helper"},
    )
    assert result["status"] == "error"
    assert "already registered" in result["message"]
    assert not (home / "skills" / "incident-review").exists()


async def test_skills_install_overwrite_refreshes_index_without_restart(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    await _rpc(daemon, "skills.list", {})
    await _rpc(
        daemon,
        "skills.install",
        {
            "name": "incident-review",
            "content": SKILL_MD.replace("tags: [operations, review]", "tags: [updated]"),
        },
    )
    listed = await _rpc(daemon, "skills.list", {"tags": ["updated"]})
    assert [row["skill_id"] for row in listed["skills"]] == ["incident-review"]
    got = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert got["skill"]["meta"]["tags"] == ["updated"]


async def test_agents_unregister_directory_failure_keeps_registry(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    store = daemon._get_handler("agents.list").__self__._store()

    def fail_remove(directory):
        raise OSError("directory busy")

    monkeypatch.setattr(store, "_remove_dir", fail_remove)
    result = await _rpc(daemon, "agents.unregister", {"id": "incident-helper"})
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    monkeypatch.undo()
    assert (await _rpc(daemon, "agents.get", {"id": "incident-helper"}))["status"] == "ok"
    assert (home / "agents" / "incident-helper" / "AGENT.md").is_file()
    assert not list(home.glob("agents/.incident-helper-deleting-*"))


async def test_agents_memory_index_failure_rolls_back_memory_file(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    index_path = home / "agents" / "incident-helper" / "MEMORY.md"
    before = index_path.read_text(encoding="utf-8")

    def fail_open(path, *args, **kwargs):
        if Path(path) == index_path:
            raise OSError("index write failed")
        return original_open(path, *args, **kwargs)

    from agent_runtime import persistent_agents

    original_open = builtins.open
    monkeypatch.setattr(persistent_agents, "open", fail_open, raising=False)
    result = await _rpc(
        daemon,
        "agents.memory.append",
        {"id": "incident-helper", "lesson": "This entry must roll back."},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    monkeypatch.undo()
    assert index_path.read_text(encoding="utf-8") == before
    assert list((home / "agents" / "incident-helper" / "memory").glob("*.md")) == []


async def test_agents_memory_partial_index_write_rolls_back(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    index_path = home / "agents" / "incident-helper" / "MEMORY.md"
    before = index_path.read_text(encoding="utf-8")

    class PartialWriter:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, content):
            self.handle.write(content)
            self.handle.flush()
            raise OSError("partial index write")

    def fail_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if Path(path) == index_path:
            return PartialWriter(handle)
        return handle

    from agent_runtime import persistent_agents

    original_open = builtins.open
    monkeypatch.setattr(persistent_agents, "open", fail_open, raising=False)
    result = await _rpc(
        daemon,
        "agents.memory.append",
        {"id": "incident-helper", "lesson": "This partial entry must roll back."},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    monkeypatch.undo()
    assert index_path.read_text(encoding="utf-8") == before
    assert list((home / "agents" / "incident-helper" / "memory").glob("*.md")) == []


async def test_skills_uninstall_index_failure_restores_original_skill(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    dispatcher = daemon._get_handler("skills.list").__self__
    store = dispatcher._store()
    skill_path = home / "skills" / "incident-review" / "SKILL.md"

    def fail_remove(skill_id):
        raise sqlite3.OperationalError("index unavailable")

    monkeypatch.setattr(store, "_remove_index", fail_remove)
    deleted = await _rpc(daemon, "skills.delete", {"name": "incident-review"})
    assert deleted["status"] == "error"
    assert deleted["code"] == "skills_persistence_failed"
    monkeypatch.undo()
    assert skill_path.read_text(encoding="utf-8") == SKILL_MD
    got = await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
    assert got["status"] == "ok"


async def test_agents_unregister_delete_failure_restores_directory(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    store = daemon._get_handler("agents.list").__self__._store()
    original_connect = store.db_path

    from agent_runtime import persistent_agents

    original_open = persistent_agents._connect

    class FailingConnection:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            connection = self.connection.__enter__()
            original_execute = connection.execute

            def execute(query, *args):
                if query.startswith("DELETE FROM agent_registry"):
                    raise sqlite3.OperationalError("database unavailable")
                return original_execute(query, *args)

            connection.execute = execute
            return connection

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

    def fail_connect(path):
        assert Path(path) == original_connect
        return FailingConnection(original_open(path))

    monkeypatch.setattr(persistent_agents, "_connect", fail_connect)
    result = await _rpc(daemon, "agents.unregister", {"id": "incident-helper"})
    assert result["status"] == "error"
    assert result["code"] == "agents_persistence_failed"
    monkeypatch.undo()
    assert (await _rpc(daemon, "agents.get", {"id": "incident-helper"}))["status"] == "ok"
    assert (home / "agents" / "incident-helper" / "AGENT.md").is_file()
    assert not list(home.glob("agents/.incident-helper-deleting-*"))


async def test_agents_memory_cap_precedes_content_reads(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    memory_dir = home / "agents" / "incident-helper" / "memory"
    for index in range(200):
        (memory_dir / f"valid-{index:03}.md").write_text("valid memory", encoding="utf-8")
    broken = memory_dir / "a-broken.md"
    broken.write_text("---\nname: [unterminated\n---\ninvalid", encoding="utf-8")
    now = 2_000_000_000
    for index in range(200):
        path = memory_dir / f"valid-{index:03}.md"
        timestamp = now - index
        path.touch()
        os.utime(path, (timestamp, timestamp))
    os.utime(broken, (now - 1000, now - 1000))
    original_read_text = Path.read_text

    def checked_read_text(path, *args, **kwargs):
        if path == broken:
            raise AssertionError("memory outside newest 200 was read")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", checked_read_text)
    result = await _rpc(daemon, "agents.memory.list", {"id": "incident-helper", "top_k": 1})
    assert result["status"] == "ok"
    assert result["count"] == 1


async def test_skill_id_conflicts_across_agents_fail_without_overwrite(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.register", {"definition": {**AGENT_DEFINITION, "id": "other"}})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    first_path = home / "agents" / "incident-helper" / "skills" / "incident-review" / "SKILL.md"
    before = first_path.read_text(encoding="utf-8")
    result = await _rpc(
        daemon,
        "agents.skills.register",
        {"id": "other", "skill_md": SKILL_MD.replace("Review incidents", "Other")},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_invalid_params"
    assert "already registered" in result["message"]
    assert first_path.read_text(encoding="utf-8") == before
    restarted = _daemon(tmp_path, "restarted")
    got = await _rpc(restarted, "skills.get", {"skill_id": "incident-review"})
    assert got["skill"]["meta"]["source_agent"] == "incident-helper"
    assert got["skill"]["skill_md"] == before


async def test_agent_skill_same_agent_update_survives_restart(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    await _rpc(daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": SKILL_MD})
    updated = SKILL_MD.replace("tags: [operations, review]", "tags: [updated]")
    result = await _rpc(
        daemon, "agents.skills.register", {"id": "incident-helper", "skill_md": updated}
    )
    assert result["status"] == "ok"
    restarted = _daemon(tmp_path, "restarted")
    got = await _rpc(restarted, "skills.get", {"skill_id": "incident-review"})
    assert got["skill"]["meta"]["tags"] == ["updated"]
    assert got["skill"]["meta"]["source_agent"] == "incident-helper"


async def test_agent_skill_rejects_absolute_path_under_test_root(home, tmp_path):
    daemon = _daemon(tmp_path)
    await _rpc(daemon, "agents.register", {"definition": AGENT_DEFINITION})
    existing = tmp_path / "absolute-target"
    existing.mkdir()
    marker = existing / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    traversal = SKILL_MD.replace("name: incident-review", f"name: {existing}")
    result = await _rpc(
        daemon,
        "agents.skills.register",
        {"id": "incident-helper", "skill_md": traversal},
    )
    assert result["status"] == "error"
    assert result["code"] == "agents_invalid_params"
    assert marker.read_text(encoding="utf-8") == "keep"


async def test_rpc_dispatch_returns_visible_error_code_for_invalid_agent(home, tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AUTH_ENFORCE", "0")
    daemon = _daemon(tmp_path)
    daemon._mlx_attach_enabled = False
    response = await daemon._dispatch(
        {
            "jsonrpc": "2.0",
            "id": 912,
            "method": "agents.get",
            "params": {"id": "missing"},
        }
    )
    assert "result" not in response
    assert response["error"]["code"] == "agents_not_found"
    assert "missing" in response["error"]["message"]


async def test_skill_write_and_index_are_atomic(home, tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    dispatcher = daemon._get_handler("skills.list").__self__
    store = dispatcher._store()

    def fail_index(skill_id, metadata):
        raise sqlite3.OperationalError("index unavailable")

    monkeypatch.setattr(store, "_index_skill", fail_index)
    result = await _rpc(daemon, "skills.register", {"skill_md": SKILL_MD})
    assert result["status"] == "error"
    assert result["code"] == "skills_persistence_failed"
    assert not (home / "skills" / "incident-review").exists()
    assert await _rpc(daemon, "skills.get", {"skill_id": "incident-review"})
