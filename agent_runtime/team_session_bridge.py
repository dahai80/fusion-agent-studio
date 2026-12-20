from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 30.0


@dataclass
class TeamSessionForwardError(Exception):
    code: str
    message: str

    def __post_init__(self) -> None:
        super().__init__(self.message)


class TeamSessionBridge:
    # Issue #933 (cowork#834): when a conversation is bound to a cowork
    # team session, each user turn must be POSTed to cowork's
    # /api/cowork/run/{run_id}/messages so the cowork side executes the
    # turn. Studio keeps task-store + conversation persistence (single
    # Control Plane split: cowork owns execution only).

    def __init__(self, base_url: str, *, token: str | None = None, client: Any = None):
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = client

    @classmethod
    def from_env(cls) -> "TeamSessionBridge | None":
        base_url = os.environ.get("FUSION_COWORK_BASE_URL", "").strip()
        if not base_url:
            return None
        token = os.environ.get("FUSION_COWORK_SERVICE_TOKEN", "").strip() or None
        return cls(base_url, token=token)

    def _client_for_call(self) -> Any:
        if self._client is not None:
            return self._client
        return httpx.Client(timeout=DEFAULT_TIMEOUT_S)

    def forward_turn_sync(
        self,
        run_id: str,
        message: str,
        *,
        team_id: str | None = None,
        member: str | None = None,
        task_title: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"message": message}
        if team_id:
            body["team_id"] = team_id
        if member:
            body["member"] = member
        if task_title:
            body["task_title"] = task_title
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if trace_id:
            headers["x-trace-id"] = trace_id
        url = f"{self._base_url}/api/cowork/run/{run_id}/messages"
        logger.info("team session forward started run=%s team=%s", run_id, bool(team_id))
        try:
            response = self._client_for_call().post(url, json=body, headers=headers)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("team session forward http failed run=%s: %s", run_id, exc)
            raise TeamSessionForwardError(
                "TEAM_SESSION_FORWARD_FAILED", f"cowork team-session forward failed: {exc}"
            ) from exc
        except Exception as exc:
            logger.warning("team session forward transport failed run=%s: %s", run_id, exc)
            raise TeamSessionForwardError(
                "TEAM_SESSION_FORWARD_FAILED", f"cowork team-session transport failed: {exc}"
            ) from exc
        try:
            result = response.json()
        except Exception:
            result = {}
        logger.info("team session forward completed run=%s status=%s", run_id, result.get("status"))
        return result

    async def forward_turn(
        self,
        run_id: str,
        message: str,
        *,
        team_id: str | None = None,
        member: str | None = None,
        task_title: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        import asyncio

        return await asyncio.to_thread(
            self.forward_turn_sync,
            run_id,
            message,
            team_id=team_id,
            member=member,
            task_title=task_title,
            trace_id=trace_id,
        )
