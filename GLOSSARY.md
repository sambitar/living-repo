# living-repo

A loop that turns coordination contracts into verified repository changes: RTGit owns the contract, SKL skills propose typed edits, and the host enforces scope and runs checks in an isolated checkout.

## Language

**Contract**:
A signed, committed unit of coordinated work in RTGit. It states an objective, carries claims, and binds evidence and a verdict to commit OIDs.
_Avoid_: ticket, task, issue

**WorkOrder**:
living-repo's read-only projection of a Contract, adding the skill and check profile a worker needs. It is derived from the Contract and never authored independently.
_Avoid_: contract, job, request

**Contract metadata**:
The versioned, machine-readable block inside a Contract's description that names the skill and check profile. Exactly one is required for a Contract to be processable.
_Avoid_: sidecar, manifest, config

**Claim**:
A scoped permission on a Contract, expressed as `mode:type:value`. Only an explicitly write-capable mode grants write authority.
_Avoid_: scope, permission

**Write authority**:
The set of repository paths a Contract permits a worker to change. Derived only from file claims whose mode is explicitly write-capable; unknown modes grant nothing.
_Avoid_: allowed_paths, scope

**Readable paths**:
The set of repository paths a worker may inspect. File claims with a recognized mode grant read access regardless of whether they grant write authority, excluding sensitive paths.
_Avoid_: allowed_paths, read scope

**Sensitive path**:
A repository path that no WorkOrder may read or write regardless of claims, covering secrets, keys, and the git metadata directory, plus repository-configured additions.
_Avoid_: forbidden file, blacklist

**Check profile**:
A named, repository-committed definition of an executable acceptance check. A Contract names the profile; it never carries the command itself.
_Avoid_: check_command, test command

**Checkout**:
A disposable, isolated git worktree created per Contract, where edits, checks, and the resulting commit happen. The live working tree is never modified.
_Avoid_: workspace, sandbox, copy

**Evidence**:
RTGit's structured record that a named command produced a pass or fail result against a specific commit.
_Avoid_: proof, log

**Verified**:
A Contract status meaning evidence and a verdict are bound to a commit. It says nothing about whether that commit has been merged.
_Avoid_: settled, merged, approved

**Worker skill**:
An SKL skill that proposes typed edits for a WorkOrder. It executes nothing.
_Avoid_: agent, healer

**Verifier skill**:
An SKL skill that reviews a proposed change and returns an accept or reject verdict.
_Avoid_: judge, reviewer

**Proposed edit**:
A typed whole-file replacement or deletion that a worker asks the host to apply. Only the host applies it, and only inside a Checkout.
_Avoid_: patch, diff, hunk

**Commit set**:
The complete set of path changes a run would commit, including both sides of every rename and copy. Every entry must fall within write authority or the run fails.
_Avoid_: diff, patch list

**Release**:
Returning a claimed Contract to the unassigned proposed state after a transient failure, so a later run can claim it again. A released Contract carries no failure evidence; the failure is recorded only in the local run record.
_Avoid_: unclaim, rollback

**Reconcile**:
Finishing verification for a partial Checkout when passing evidence is already bound to its branch, or removing the branch and releasing the Contract when the run is incomplete.
_Avoid_: recover, cleanup
