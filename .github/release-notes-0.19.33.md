# Fusion Agent Studio 0.19.33

## Behavior changes this release

None.

## Other changes

- Packaging and release automation only (Refs #1011). The maintenance workflow checks the reviewed tree and CI before uploading to PyPI. The Homebrew refresh uses published file digests.
- Application code and dependency constraints are unchanged from v0.19.32. This release does not include the pending stream cleanup change (#1010) or unrelated development on main.
- Rollback: reinstall `fusion-agent-studio==0.19.32` from PyPI. Do not replace an existing release or reuse its version.
