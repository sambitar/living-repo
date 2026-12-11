# Implementation plan

The design is settled in [GLOSSARY.md](../GLOSSARY.md) and [docs/adr/](adr/). Implement in four layers, in order. Each layer must have its own passing tests before the next begins. Do not change the design decisions in the ADRs; if one turns out to be wrong, write a new ADR rather than quietly deviating.

## Layer 1 — Config and metadata

New modules: `living_repo/errors.py`, `config.py`, `metadata.py`, `scope.py`. Tests: `tests/test_config.py`, `tests/test_metadata.py`, `tests/test_scope.py`.

Acceptance criteria:

- `.living-repo.toml` is loaded from the base git ref (`HEAD`) with `git show`; the working-tree file is used only when the directory is not a git repository. A missing or invalid file fails closed.
- The config schema is strict: named `check_profiles` with an argv `command` array, a required positive `timeout_s`, optional `protected_paths`; optional repo-level `sensitive_paths`. A shell-string command is rejected.
- A contract's ` ```living-repo ` fenced JSON block is parsed from `description`; exactly one block, `v == 1`, non-empty `skill` and `check_profile`, no unknown keys.
- Claims are parsed from `scope.claims`. Only file claims with an explicitly write-capable mode (`exclusive`, `shared`) grant write authority; any other file-claim mode fails closed; non-file claims grant nothing.
- Glob matching is segment-aware: `*` does not cross `/`, `**` does. Sensitive paths (hard-coded plus repo additions) are refused at claim time when explicitly targeted and always at per-path time. The config file and profile protected paths are never writable.
- `resolve_within` rejects absolute paths, `..`, and symlinks that resolve outside the repository root.

## Layer 2 — RTGit adapter

Add the gateway to `living_repo/rtgit.py` alongside the old client; the old client is deleted in layer 4. Keep `MemoryRtgitGateway` for offline tests, with `create_contract` as a test-only helper.

Acceptance criteria:

- Protocol: `list_open`, `load_contract`, `claim`, `accept`, `activate`, `attach_evidence`, `complete`, `verify`, `reject`, `abandon`, `release`.
- `list_open` runs `contract list --open --json`; `load_contract` reads `.rtgit/contracts/<id>.json` and cross-checks `contract_id` and status against the list entry.
- The command runner is injectable so argv can be asserted without the binary. `--as` and `--no-sign` come from explicit configuration.
- `release` preserves the full contract JSON, setting `status: proposed` and `assignees: []` via `contract update --file -`.
- A real-binary integration test runs only when `rtgit` is on PATH.

## Layer 3 — Checkout and audit

New module: `living_repo/checkout.py`. Tests: `tests/test_checkout.py`.

Acceptance criteria:

- Exclusive lock at `.git/living-repo/lock`; worktree at `.git/living-repo/worktrees/<contract-id>`; base is the live HEAD; branch is `living/<contract-id>`.
- Stale worktrees are recovered by pid metadata plus `git worktree prune`; cleanup runs in `finally`. Success keeps the branch; failure deletes it.
- Refs are snapshotted before and after a run; any ref outside the contract branch moving is a hard failure.
- Commit set: `git add -A`, then `git diff --cached --name-status -z --diff-filter=ACDMRTUXB`; both sides of renames/copies are audited.
- The commit runs with `-c core.hooksPath=<empty>` and `--no-verify`.

## Layer 4 — Engine, skills, CLI

Rewrite `contracts.py`, `engine.py`, `cli.py`, `setup_skills.py`, and `skills/*`. Tests: `tests/test_engine.py`, `tests/test_cli.py`.

Acceptance criteria:

- `WorkOrder` is the projection; `propose_edit` supports `replace` and `delete`.
- Readable content is capped at 256 KiB; binaries are skipped and reported; sensitive paths and symlink escapes are never read.
- The verifier receives the contract objective, commit set, real unified diff (256 KiB cap), and check output (64 KiB cap); it is reject-only and runs before the commit.
- Failure taxonomy: transient failures release the contract; judgment failures mark it `rejected`.
- CLI: `run [repo]` with `--contract`, `--dry-run`, `--keep-failed`, `--json`; exit 0 all verified or nothing to do, 1 any contract failed, 2 setup error.
- Offline/Memory mode uses `MemoryRtgitGateway` with a real git Checkout, so commit-bound evidence still works. A non-git temp-copy checkout remains an unimplemented fallback.
