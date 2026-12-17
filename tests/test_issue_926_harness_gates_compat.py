# Issue #926: cowork deck execution imports fusion_harness.gates
# (research_gate / static_gate / visual_gate, first shipped in 0.55.0) in the
# shared monorepo venv. agent-studio's pin must admit that release line and
# the runtime must import cleanly against it.
from __future__ import annotations

import tomllib
from pathlib import Path


def test_fusion_harness_pin_admits_gates_release_line():
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    deps = pyproject["project"]["dependencies"]
    pin = next(d for d in deps if d.startswith("fusion-harness"))
    assert ">=0.35.0" in pin
    upper = int(pin.split("<")[1].split(".")[1])
    assert upper >= 61, f"pin {pin} still excludes fusion-harness>=0.55 (gates)"


def test_fusion_harness_gates_module_importable_with_contract_apis():
    import fusion_harness.gates as gates

    for name in ("research_gate", "static_gate", "visual_gate"):
        assert callable(getattr(gates, name)), f"missing gate: {name}"
