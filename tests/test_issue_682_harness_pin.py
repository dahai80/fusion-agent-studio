"""#682/#701/#702/#707/#714/#716/#748: fusion-harness pin must admit the kernel surface.

0.11.0 shipped spawn_protocol (brief contract, #701) and artifact_channel /
playbook / cache_discipline (#702). 0.12.0 shipped the team kernel —
TeamDefinition / TeamRuntime / TeamTaskBoard / mailbox (harness issue #31) —
which the teams.* dispatcher and lead tools consume directly (#707).
0.13.0 shipped checkpoint_binding / scoped_permissions / dag_node /
trajectory (harness K1-K3, issues #34/#35/#36) — checkpoint binding is the
#714 part-1 re-point target. 0.14.0 shipped the C1 TeamMessage extension
(msg_id/reply_to/mentions/attachments/audio_ref+transcript, harness issue
#38) and dag_node lenient coercion (#39) — the teams.* chat passthrough
(#716) targets it. 0.20.0 is the batch release for harness #63-#65 — per-run
event streams, steer_member supplement queue, and task wakeup rules
(add_wakeup) — consumed by the run replay RPCs (#750), mid-run steering
(#748), and wakeup scheduling (#749). 0.21.0 ships HumanGate generic queue
surface (harness #66: list_questions / single-winner resolve) consumed by
the #557 human_input node queue mechanics (#756). 0.22.0 ships the
destructive_gate ApprovalGate (classify / request / decide / issue_token /
redeem) wired into the funnel admission path (#770) and artifact_scan
(scan_artifact / ArtifactQuarantine / stamp_untrusted) wired at the
artifact_bridge load boundary (#770). 0.26.0 ships the P-series compaction
knobs — CompactionConfig.trigger_ratio / should_auto_compact (#122) and the
post-compaction validator hook + compaction_validated event (#131) — wired
through the AS Compactor.should_compact choke point and
kernel_wiring.build_compaction_config (#775). 0.27.0 ships the tier stack —
VALID_MODEL_TIERS / TeamMember.model_tier (#141), TIER_POLICY +
recommend_tier (#142), and the #124 fan-out ladder constants — wired into
the teams dispatcher (tier passthrough + ladder pre-validation + tier
provenance, #778). 0.30.0 admits "destructive_gate" to the team mailbox
MSG_TYPES (harness #153) — the typed approval inbox extension (#785)
surfaces those cards and resolves the host-side ApprovalGate question.
0.31.0 ships the TURN_INTERRUPT / TURN_REBIND hook events (harness #156) —
the HookEvent count-pin in test_issue_333_hooks pins 28 members against
them. 0.32.0 ships TeamMember.privacy + VALID_PRIVACY_MODES (harness #173) —
the per-worker privacy passthrough (#813 follow-up) validates against it in
the teams dispatcher. Versions 0.17.0-0.26.x predate the tier surface and
are excluded; 0.28.x-0.31.x predate the privacy surface. 0.34.0 ships the
evolution kernel — EvolutionMemory / paired selection / prompt-evolution
loop (harness #178-#184) and CompactionConfig.summary_instructions
(harness #190/#191) — wired through kernel_wiring.build_compaction_config
(#831). 0.35.0 ships the summary source guard (SJC, harness #194) and the
summary refusal/failure classifier with reworded retry — the studio
Compactor inherits both via the _fh_compactor base. 0.36.0-0.38.x are
purely additive (report_gate, horizon — harness #205/#207), consumed
opt-in; the upper bound admits them so pip check stays clean on current
kernel releases (issue #842). Range after the #922 bump: >=0.35.0,<0.53;
issue #926 widened the upper bound to <0.61 because fusion-harness 0.55.0
introduces the fusion_harness.gates module (research_gate / static_gate /
visual_gate) that agent-studio consumes — 0.53.0-0.60.x additive kernel
releases are admitted for shared-venv co-installability with cowork.
Audit 2026-12-21 widened the upper bound to <0.71: 0.65.0 ships #359
(should_compact manual-tier-first) and 0.70.3 ships #380
(_supplement_queues as Dict[str, List[Queue]]), contracts the suite
now tests directly. Issue #964 widened the upper bound to <0.77 so the
0.76.0 release line (cas_gate, consumed by agent_runtime/stop_evidence.py)
resolves from PyPI; 0.72.2 stays excluded pending review via an explicit
!= exclusion.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version


def _harness_pin() -> str:
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [d for d in data["project"]["dependencies"] if d.startswith("fusion-harness")]
    assert len(deps) == 1
    return deps[0].split("fusion-harness", 1)[1].strip()


def test_pin_admits_installed_kernel_surface():
    spec = SpecifierSet(_harness_pin())
    assert Version("0.35.0") in spec
    # 0.36-0.38 additive releases must stay admitted (#842)
    assert Version("0.36.0") in spec
    assert Version("0.38.0") in spec
    # 0.40 admission: selection.anchor_violations (fusion-harness #223)
    assert Version("0.40.0") in spec
    # 0.39.0-0.52.x additive kernel releases admitted by the #922 bump
    assert Version("0.52.2") in spec
    # 0.53.0+ admitted by the #926 widening to <0.61 (gates module)
    assert Version("0.53.0") in spec
    assert Version("0.55.0") in spec
    assert Version("0.60.9") in spec
    # 0.61.0-0.70.3 admitted by the audit-2026-12-21 widening to <0.71:
    # 0.65.0 ships harness #359 (should_compact manual tier first) and
    # 0.70.3 ships #380 (team_runtime._supplement_queues is a
    # Dict[str, List[Queue]]) — the studio suite now pins both contracts.
    assert Version("0.61.0") in spec
    assert Version("0.65.0") in spec
    assert Version("0.70.3") in spec
    # 0.76.0 admitted by the #964 widening to <0.77 (cas_gate)
    assert Version("0.76.0") in spec
    # 0.72.2 stays excluded pending review (audit 2026-12-21)
    assert Version("0.72.2") not in spec


def test_pin_still_bounds_minor_and_major():
    spec = SpecifierSet(_harness_pin())
    assert Version("0.11.0") not in spec
    assert Version("0.13.0") not in spec
    assert Version("0.14.0") not in spec
    assert Version("0.16.0") not in spec
    assert Version("0.19.0") not in spec
    assert Version("0.20.0") not in spec
    assert Version("0.22.0") not in spec
    assert Version("0.25.0") not in spec
    assert Version("0.26.0") not in spec
    assert Version("0.28.0") not in spec
    assert Version("0.29.0") not in spec
    assert Version("0.30.0") not in spec
    assert Version("0.31.0") not in spec
    assert Version("1.0.0") not in spec
    assert Version("0.32.0") not in spec
    assert Version("0.33.0") not in spec
    assert Version("0.34.0") not in spec
    assert Version("0.6.9") not in spec
