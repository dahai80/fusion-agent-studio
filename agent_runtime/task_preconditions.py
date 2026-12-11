"""Issue #888: deterministic task preconditions.

Task-brief branches like "if the host is busy, defer instead of working"
are enforced by nothing — the member model treats "defer if X" as optional
color and burns its whole budget polling a busy host. The decision "is the
quiet window open?" is a deterministic probe, so it must not be routed
through the model at all: the harness evaluates the precondition list
BEFORE the member ever sees the prompt, fail-visible.

MVP (per issue): one probe kind (port_free — any TCP listener on the port
means the host is busy), one on_fail policy (defer — skip the dispatch,
optionally schedule a wakeup rule, never charge the member).
"""

import logging
import subprocess

logger = logging.getLogger(__name__)

_SUPPORTED_ON_FAIL = ("defer",)


def _port_has_listener(port: int) -> bool:
    # Primary probe: lsof (matches the operator mental model — the same
    # command the task brief used to describe). Fallback: a loopback connect
    # probe when lsof is unavailable (Linux containers without lsof).
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            timeout=5,
        )
        if out.returncode == 0 and str(out.stdout or "").strip():
            return True
        if out.returncode == 1 and not str(out.stdout or "").strip():
            return False
    except (OSError, subprocess.SubprocessError) as e:
        logger.info("precondition lsof probe unavailable port=%d err=%s", port, e)
    import socket

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def evaluate_preconditions(preconditions) -> tuple[dict | None, str]:
    # Returns (failed_spec, detail); (None, "") when every probe passes.
    # Raises ValueError on a malformed spec — a precondition the harness
    # cannot evaluate must fail visibly, never pass silently.
    for raw in preconditions or []:
        spec = raw if isinstance(raw, dict) else {}
        kind = str(spec.get("kind", "") or "")
        on_fail = str(spec.get("on_fail", "defer") or "defer")
        if on_fail not in _SUPPORTED_ON_FAIL:
            raise ValueError(
                f"unsupported precondition on_fail: {on_fail!r} "
                f"(supported: {', '.join(_SUPPORTED_ON_FAIL)})"
            )
        if kind == "port_free":
            try:
                port = int(spec.get("port", 0) or 0)
            except (TypeError, ValueError):
                raise ValueError(f"port_free precondition needs an integer port, got {spec.get('port')!r}")
            if port <= 0 or port > 65535:
                raise ValueError(f"port_free precondition needs a valid port, got {port}")
            if _port_has_listener(port):
                detail = f"port_free({port}) failed: a listener is bound, host is busy"
                logger.info("precondition failed kind=port_free port=%d", port)
                return spec, detail
            logger.info("precondition passed kind=port_free port=%d", port)
        else:
            raise ValueError(f"unsupported precondition kind: {kind!r} (supported: port_free)")
    return None, ""
