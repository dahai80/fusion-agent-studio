# Issue #895: the teams registry (definitions, task boards, inboxes,
# wakeups, member spend) used to live only in daemon memory — any daemon
# restart wiped every team. TeamsPersistence writes one state directory per
# team under <studio_home>/teams-state/ and rebuilds the registry on boot.
#
# Crash bound (acceptance #2): every artifact is written to a temp file and
# moved into place with os.replace (atomic on POSIX), so a SIGKILL between a
# mutation and the flush leaves the previous consistent snapshot on disk —
# at most the last uncheckpointed mutation is lost, never the whole registry.
#
# Kernel save_state/load_state (fusion-harness) carries tasks, inboxes,
# lifecycle and task_seq; the full definition params and the spend ledgers
# are persisted alongside because the kernel state file only stores a
# definition subset (name/namespace_key/lead_budget_tokens).
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from agent_runtime.paths import studio_home

logger = logging.getLogger(__name__)

_DEF_FILE = "definition.json"
_STATE_FILE = "state.json"
_SPEND_FILE = "spend.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True)
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


class TeamsPersistence:
    # failed=True means the store could not be initialized (or a flush
    # failed hard); the dispatcher then refuses team mutations with a
    # visible error instead of silently degrading to memory-only
    # (acceptance #3).
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root else studio_home() / "teams-state"
        self.failed = False
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.failed = True
            logger.error("teams persistence init failed dir=%s err=%s", self.root, e)

    def team_dir(self, name: str) -> Path:
        return self.root / name

    def save(
        self,
        name: str,
        definition_params: dict,
        team_rt: Any,
        harness_spend: dict,
        dispatcher_spend: dict,
    ) -> None:
        if self.failed:
            raise RuntimeError("teams persistence unavailable (init failed)")
        d = self.team_dir(name)
        try:
            d.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(d / _DEF_FILE, definition_params)
            # kernel save_state writes its own file; render to tmp then move
            state_tmp = d / (_STATE_FILE + ".tmp")
            team_rt.save_state(str(state_tmp))
            os.replace(state_tmp, d / _STATE_FILE)
            _atomic_write_json(
                d / _SPEND_FILE, {"harness": harness_spend, "dispatcher": dispatcher_spend}
            )
            logger.info("teams persistence saved team=%s dir=%s", name, d)
        except Exception as e:
            self.failed = True
            logger.error("teams persistence save failed team=%s err=%s", name, e)
            raise

    def remove(self, name: str) -> None:
        d = self.team_dir(name)
        try:
            if d.exists():
                for p in sorted(d.glob("*"), reverse=True):
                    if p.is_file():
                        p.unlink()
                d.rmdir()
            logger.info("teams persistence removed team=%s", name)
        except Exception as e:
            logger.error("teams persistence remove failed team=%s err=%s", name, e)

    def list_teams(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.name for p in self.root.iterdir() if (p / _DEF_FILE).exists())

    async def restore_into(self, register) -> dict[str, Any]:
        # register(raw_params) must await a full teams.register and return
        # the TeamRuntime; spend and kernel state are layered on afterwards
        # (state load after register so the runtime exists).
        restored: dict[str, Any] = {}
        for name in self.list_teams():
            d = self.team_dir(name)
            try:
                params = _read_json(d / _DEF_FILE)
                team_rt = await register(params)
                if team_rt is None:
                    raise RuntimeError("register did not return a team runtime")
                state_path = d / _STATE_FILE
                if state_path.exists():
                    team_rt.load_state(str(state_path))
                spend_path = d / _SPEND_FILE
                if spend_path.exists() and isinstance(getattr(team_rt, "_member_spent", None), dict):
                    saved = _read_json(spend_path).get("harness") or {}
                    for member, tokens in saved.items():
                        team_rt._member_spent[member] = max(
                            int(tokens), int(team_rt._member_spent.get(member, 0))
                        )
                restored[name] = {"team_rt": team_rt, "spend": spend_path}
                logger.info("teams persistence restored team=%s", name)
            except Exception as e:
                # One broken team snapshot must not block the others; the
                # error is loud and the team stays absent from the registry.
                logger.error("teams persistence restore failed team=%s err=%s", name, e)
        return restored
