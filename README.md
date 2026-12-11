# living-repo

**Self-maintaining Git repositories powered by [RTGit](https://github.com/sambitar/rtgit) and [SKL (3aL)](https://github.com/sambitar/skl).**

[![CI](https://github.com/sambitar/living-repo/actions/workflows/ci.yml/badge.svg)](https://github.com/sambitar/living-repo/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Powered by skl-3al](https://img.shields.io/badge/skl--3al-1.0.0%2B-brightgreen.svg)](https://pypi.org/project/skl-3al/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

`living-repo` turns a Git repository into a self-healing, scope-locked system by composing two elementary infrastructure bricks:

1. **[RTGit](https://github.com/sambitar/rtgit)** — Git-native coordination: signed, committed **Contracts** with explicit **claims** defining what may be read and written, plus commit-bound **Evidence** and **Verification**.
2. **[SKL / 3aL](https://github.com/sambitar/skl)** (`pip install skl-3al`) — Agent as a Library: zero-dependency, contract-first skill packages (`SKILL.md` + `skill.json`) with typed `@dataclass` I/O, automatic repair, and host-owned **propose/apply** tools.

```text
RTGit Contract (signed scope + objective)
  │
  ▼
living-repo claims contract -> creates isolated git worktree (`living/<id>`)
  │
  ▼
SKL worker skill (`test_healer`, `doc_syncer`) proposes whole-file edits
  │
  ▼
Scope guard + Trusted `.living-repo.toml` check + Commit-set audit + Verifier skill
  │
  ▼
Commit on `living/<id>` -> attach commit-bound RTGit evidence -> verify -> remove worktree
```

> This is a reference implementation of the pattern, not an unattended service. The guarantees below are the ones it actually enforces; the gaps are listed explicitly.

---

## Built from Elementary Bricks

Software infrastructure gets fragile when everything is fused into one monolith. `living-repo` is intentionally small because the hard primitives live in its two dependencies:

- **[RTGit](https://github.com/sambitar/rtgit)** handles multi-party coordination, file/directory scope locks, signed history, and verification gates.
- **[SKL (Agent as a Library)](https://github.com/sambitar/skl)** handles model execution, typed contracts, token budgets, and propose/apply safety — with **zero runtime dependencies**.

If you care about building trustworthy, auditable AI infrastructure for humanity — where autonomous systems can improve real software, documentation, and public goods without blind trust — **take these bricks, compose them, break them, and build bigger things on top of them.**

---

## Use Any AI Model

`living-repo` is **model-agnostic** through SKL's `Provider` protocol:

- **Any OpenAI-compatible API** (OpenAI, DeepSeek, OpenRouter, Together, Groq, local **Ollama**, **vLLM**, etc.) works out of the box by setting `SKL_API_URL`, `SKL_MODEL`, and your API key (`DEEPSEEK_API_KEY`).
- **Any custom backend** (Anthropic, Gemini, Bedrock, or internal gateways) plugs into `LivingEngine(..., provider=..., verifier_provider=...)` by implementing SKL's two-method `Provider` protocol.
- **Independent verification**: Pass a different model or provider as `verifier_provider` so the semantic verifier is genuinely independent of the worker.

---

## Trust and Containment

- Worker skills propose typed whole-file replacements and deletions (`propose_edit`). They execute nothing; the host applies edits, and only inside the disposable Checkout.
- The acceptance check is reviewed code committed in the repository, run as an argv array (never `shell=True`) from `.living-repo.toml` at the base commit (`HEAD`) with a scrubbed environment (`HOME` pointed at an empty temp directory; only `PATH`, `TMPDIR`/`TEMP`/`TMP`, locale, and `VIRTUAL_ENV` — no API keys or tokens). When `--sandbox auto` (default) or `--sandbox required` is used, checks run inside an OS sandbox (`sandbox-exec` on macOS, `bwrap` on Linux) that denies network access and host writes outside the Checkout and temp directories. Use `--sandbox required` in CI/production so checks fail closed if no OS sandbox is available.
- Check output is streamed in 4 KiB chunks into a fixed 64 KiB buffer; excess is drained and discarded, so a process that spams gigabytes costs O(1) memory. On POSIX the child also receives lightweight `RLIMIT_CPU` and `RLIMIT_NOFILE` bounds and is killed by process group on timeout.
- Write authority comes only from file claims whose mode is explicitly write-capable (`exclusive`, `shared`). Unknown modes fail closed, and non-file claims never grant write scope.
- Sensitive paths (secrets, keys, `.git`) are never read or written. File contents handed to a worker are capped (256 KiB), symlinks escaping the repo are rejected, and skipped binaries are reported rather than hidden.
- A Contract's description is data. The fenced ```` ```living-repo ```` JSON block is schema-validated, never executed.
- The verifier is a **second opinion, not an independent auditor**: it runs on the same provider by default and is reject-only, judging the real `git diff` and check output.

---

## Failure Behavior

- **Transient** failures (provider/network error, budget exhaustion, malformed model output, evidence or verify CLI failure) **release** the contract back to unassigned `proposed`; a later run may claim it again.
- **Judgment** failures (check non-zero or timeout, commit-set audit violation, verifier rejection) mark the contract `rejected`. A human or CI must author a new contract.
- A failed run leaves no branch, no commit, and no RTGit failure evidence; the detail is in the local run record. `--keep-failed` retains the branch and Checkout for inspection.
- Cleanup failures are never silent: if removing the Checkout or branch fails, `RunOutcome.cleanup_error` is set, the message is appended to `RunOutcome.error`, and the CLI prints a warning to stderr.

---

## Crash Recovery

If a run dies after committing but before verifying, the `living/<contract-id>` branch is preserved. Reconcile it explicitly:

```sh
living-repo run /path/to/repo --reconcile --actor prt_...
living-repo run /path/to/repo --reconcile --contract ctr_... --dry-run --actor prt_...
```

`--reconcile` inspects the contract as committed **on the branch**:

- `verified` → remove the orphan worktree, keep the branch.
- `accepted`/`active`/`completed` with passing evidence whose commit is an ancestor of the branch head → finish `complete` (when needed) and `verify`, keep the branch.
- anything else → remove the branch and worktree, then release the contract deterministically.

Normal runs leave partial branches untouched (they are not reaped) and report `needs-reconcile` if asked to process that contract directly.

---

## Known Gaps

- No local retry cap or backoff for released contracts; a flapping provider is retried on every run.
- Contracts are processed serially; there is no bounded worker pool.
- Accepting, activating, and verifying are subject to RTGit's participant trust policy. An enrolled, signed participant is required (`--no-sign` is development-only), and agent participants may be unable to activate standing contracts.
- When running with `--sandbox none` (or `--sandbox auto` on a host without `sandbox-exec`/`bwrap`), `RLIMIT_CPU`/`RLIMIT_NOFILE`, ref snapshots, and `core.hooksPath` are detectors/limits rather than full OS containment; use `--sandbox required` in production.
- Partial `living/<id>` branches require an explicit `--reconcile`; there is no automatic crash-recovery loop.
- Discovery uses `contract list --json` plus the committed `.rtgit/contracts/<id>.json`; a first-class `contract show --json` is an open upstream ask.

---

## Quickstart

Run the self-contained offline demo (no API key required):

```sh
uv venv && uv pip install -e .
.venv/bin/living-repo demo
```

### Run on a real Git + RTGit repository

1. Commit `.living-repo.toml` on `main`:
   ```toml
   [check_profiles.unit]
   command = ["python3", "-m", "unittest", "discover", "-s", "tests"]
   timeout_s = 60
   protected_paths = ["tests/**"]
   ```
2. Open an RTGit contract (`rtgit contract new`) with a ```` ```living-repo ```` JSON block (`{"v": 1, "skill": "test_healer", "check_profile": "unit"}`) and `--claim exclusive:file_glob:<path>`.
3. Validate and run:
   ```sh
   living-repo run --dry-run /path/to/repo --actor prt_...
   living-repo run /path/to/repo --actor prt_... --json
   living-repo run /path/to/repo --reconcile --actor prt_...
   ```

---

## What Can Be Done With `living-repo`

Because `living-repo` decouples **triggers** (RTGit contracts) from **capabilities** (SKL skill packages) and **acceptance checks** (`.living-repo.toml`), you can automate any scoped maintenance task where "done" can be proven by a deterministic check:

| Use Case | Trigger | Skill | Claimed Scope | Proof (`check_profile`) |
|---|---|---|---|---|
| **Fix failing tests & lint** | CI fails on `main` | `test_healer` *(included)* | `src/**` (tests protected) | `unittest` / `pytest` / `cargo test` |
| **Keep docs in sync** | Code merges to `main` | `doc_syncer` *(included)* | `README.md`, `docs/**` | Doc / link / `skl-lint` check |
| **Patch CVEs & deps** | `pip-audit` / `cargo audit` / cron | Custom SKL skill | `pyproject.toml`, `Cargo.toml` | Audit + full test suite |
| **Repo hygiene & migrations** | Scheduled cron or release | Custom SKL skill | Targeted module glob | Typecheck + formatter + tests |
| **Issue-to-PR triage** | Labeled GitHub Issue (`auto-heal`) | `test_healer` / custom | Narrow issue-scoped files | Repro test + suite |

Every run follows the same rule: **the skill can only touch the files claimed in the contract, tests/protected paths stay locked, and a verified `living/<contract-id>` branch is only created if both the check and the verifier pass.**

---

## Automate with GitHub Actions

Want CI failures to heal themselves and open verified Pull Requests automatically? See [examples/github-action/self-heal.yml](examples/github-action/self-heal.yml) for a drop-in workflow template that:

1. Triggers when CI fails on `main` (or manually via `workflow_dispatch`).
2. Opens an RTGit contract and runs `living-repo run` with any OpenAI-compatible model (`LLM_API_KEY`, `SKL_API_URL`, `SKL_MODEL`).
3. Pushes verified `living/<contract-id>` branches and opens a PR for human review — never pushing directly to `main`.
4. Passes `inputs.contract_id` and event values through `env:` (never interpolated into `run:` scripts and always quoted), pins third-party actions to full commit SHAs, serialises overlapping runs with `concurrency`, and signs commits with the optional `RTGIT_SIGNING_KEY` secret. Without that secret it falls back to `--no-sign`, which is **development/demo only**.

---

## Run Tests & Lint

```sh
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/skl-lint living_repo
```

---

## Layout

```text
living_repo/
  contracts.py     WorkOrder, proposals, verification input/verdict, outcomes
  config.py        Trusted .living-repo.toml loader (read from the base commit)
  metadata.py      Parser for the ```living-repo block in a contract description
  scope.py         Claims, glob matching, write authority, sensitive-path guards
  rtgit.py         RtgitGateway protocol, CLI adapter, in-memory test double
  checkout.py      Lock, disposable worktree, ref snapshots, commit-set audit
  engine.py        LivingEngine: resolve -> claim -> Checkout -> propose -> check -> audit -> verify -> settle
  errors.py        Typed error hierarchy (SetupError, ConfigError, ScopeError, RtgitError, ...)
  setup_skills.py  Generates living_repo/skills/ packages via skl.create_skill
  sandbox.py       OS-level check sandboxing (macOS sandbox-exec, Linux bwrap)
  cli.py           living-repo demo | run
  skills/
    test_healer/   Proposes minimal scoped fixes for failing checks
    doc_syncer/    Keeps docs aligned with code changes
    verifier/      Reject-only verifier returning a typed verdict
examples/
  github-action/   Drop-in GitHub Actions self-healing workflow template
tests/
  test_config.py
  test_metadata.py
  test_scope.py
  test_rtgit_gateway.py
  test_checkout.py
  test_living_repo.py
  test_adversarial.py
GLOSSARY.md           Canonical domain vocabulary
docs/adr/             Architecture Decision Records
docs/IMPLEMENTATION.md  Layer plan and acceptance criteria
```

---

## Related Projects

- **[RTGit](https://github.com/sambitar/rtgit)** — Git-native coordination for humans, AI agents, and automation
- **[SKL (3aL)](https://github.com/sambitar/skl)** — Agent as a Library: embed model-backed skills in Python applications (`pip install skl-3al`)

## License

[MIT](LICENSE)
