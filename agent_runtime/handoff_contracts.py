import hashlib
import json
import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

HandoffRole = Literal["product", "architect", "dev", "qa", "deploy"]

ROLE_CHAIN: dict[str, str] = {
    "architect": "product",
    "dev": "architect",
    "qa": "dev",
    "deploy": "qa",
}

_UPSTREAM_HASH_FIELD: dict[str, str] = {
    "architect": "prd_hash",
    "dev": "arch_hash",
    "qa": "code_hash",
    "deploy": "test_hash",
}

_UPSTREAM_HASH_SOURCE: dict[str, str] = {
    "product": "spec_hash",
    "architect": "spec_hash",
    "dev": "diff_hash",
    "qa": "report_hash",
}


def canonical_hash(payload: dict) -> str:
    normalized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    priority: Literal["must", "should", "could"] = "must"


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    kind: Literal["service", "module", "tool", "ui", "data"]
    responsibility: str = Field(min_length=1, max_length=2000)
    depends_on: list[str] = []


class FileChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    change: Literal["add", "modify", "delete", "rename"]
    summary: str = Field(default="", max_length=2000)


class TestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)
    outcome: Literal["passed", "failed", "skipped"]
    duration_ms: int = Field(default=0, ge=0)


class PRDHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    requirements: list[Requirement] = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    spec_hash: str = Field(default="", max_length=64)


class ArchHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    prd_hash: str = Field(min_length=64, max_length=64)
    components: list[Component] = Field(min_length=1)
    data_flow: str = Field(min_length=1, max_length=8000)
    tech_stack: list[str] = Field(min_length=1)
    spec_hash: str = Field(default="", max_length=64)


class CodeDiffHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    arch_hash: str = Field(min_length=64, max_length=64)
    files_changed: list[FileChange] = Field(min_length=1)
    test_files: list[str] = Field(min_length=1)
    diff_summary: str = Field(min_length=1, max_length=8000)
    diff_hash: str = Field(default="", max_length=64)


class TestReportHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    code_hash: str = Field(min_length=64, max_length=64)
    results: list[TestResult] = Field(min_length=1)
    pass_rate: float = Field(ge=0.0, le=1.0)
    coverage_delta: float = Field(default=0.0)
    report_hash: str = Field(default="", max_length=64)


class DeployResultHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    test_hash: str = Field(min_length=64, max_length=64)
    status: Literal["deployed", "rolled_back", "blocked"]
    endpoint: str = Field(default="", max_length=256)
    notes: str = Field(default="", max_length=4000)


ROLE_MODELS: dict[str, type[BaseModel]] = {
    "product": PRDHandoff,
    "architect": ArchHandoff,
    "dev": CodeDiffHandoff,
    "qa": TestReportHandoff,
    "deploy": DeployResultHandoff,
}

ROLE_HASH_FIELDS: dict[str, str] = {
    "product": "spec_hash",
    "architect": "spec_hash",
    "dev": "diff_hash",
    "qa": "report_hash",
    # deploy is terminal: no downstream contract consumes its hash
    "deploy": "",
}


class HandoffValidationError(Exception):
    def __init__(self, role: str, errors: list[dict]):
        self.role = role
        self.errors = errors
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', [])) or '<root>'}: {e.get('msg', '')}"
            for e in errors[:5]
        )
        super().__init__(f"handoff validation failed for role={role}: {detail}")


class HandoffChain:
    def seal(self, role: str, payload: dict) -> dict:
        model = ROLE_MODELS.get(role)
        if model is None:
            raise HandoffValidationError(role, [{"loc": ["role"], "msg": f"unknown role {role}"}])
        data = dict(payload)
        hash_field = ROLE_HASH_FIELDS[role]
        if hash_field:
            # seal is the authoritative exit point: recompute unconditionally so
            # a stale or tampered incoming hash can never propagate downstream
            body = {k: v for k, v in data.items() if k != hash_field}
            data[hash_field] = canonical_hash(body)
        try:
            model.model_validate(data)
        except ValidationError as exc:
            errors = [
                {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
                for e in exc.errors()
            ]
            logger.warning(
                "handoff exit validation failed role=%s errors=%d", role, len(errors)
            )
            raise HandoffValidationError(role, errors) from exc
        logger.info("handoff sealed role=%s hash_field=%s", role, hash_field or "<terminal>")
        return data

    def admit(self, role: str, payload: dict, upstream: dict | None) -> dict:
        model = ROLE_MODELS.get(role)
        if model is None:
            raise HandoffValidationError(role, [{"loc": ["role"], "msg": f"unknown role {role}"}])
        try:
            model.model_validate(payload)
        except ValidationError as exc:
            errors = [
                {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
                for e in exc.errors()
            ]
            logger.warning(
                "handoff entry validation failed role=%s errors=%d", role, len(errors)
            )
            raise HandoffValidationError(role, errors) from exc

        upstream_role = ROLE_CHAIN.get(role)
        if upstream_role is not None:
            hash_field = _UPSTREAM_HASH_FIELD[role]
            claimed = payload.get(hash_field, "")
            if not isinstance(upstream, dict):
                raise HandoffValidationError(
                    role,
                    [{"loc": [hash_field], "msg": f"missing upstream {upstream_role} artifact"}],
                )
            source_field = _UPSTREAM_HASH_SOURCE[upstream_role]
            expected = upstream.get(source_field, "")
            if claimed != expected:
                raise HandoffValidationError(
                    role,
                    [
                        {
                            "loc": [hash_field],
                            "msg": (
                                f"upstream hash mismatch: {hash_field}={claimed!r} "
                                f"does not match {upstream_role}.{source_field}={expected!r}"
                            ),
                        }
                    ],
                )
        logger.info("handoff admitted role=%s", role)
        return payload
