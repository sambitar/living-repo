# Per-contract disposable Checkout

Every run happens in a disposable git worktree at `.git/living-repo/worktrees/<contract-id>`, created from the live checkout's HEAD and removed afterwards; the live working tree receives only RTGit's own contract bookkeeping (the claim and release commits), never worker edits. Edits, the acceptance check, and the resulting commit all happen there, and a successful run leaves a branch `living/<contract-id>` behind.

Why: RTGit binds evidence and verdicts to commit OIDs, and a worktree shares the repository's object database, so its commits are visible to RTGit while the live tree stays free of worker edits. Rolling back by deleting a Checkout is more trustworthy than restoring per-file text backups, and it contains the file side effects of the check, which an in-place run cannot.

Considered options: applying edits in place with text backups (cannot contain check side effects, and a mid-apply failure loses the backup map); a plain temp copy (cannot produce a commit RTGit can see).

Consequences: the RTGit path requires a git repository; offline/Memory mode falls back to a temp copy with a correspondingly weaker meaning of "verified". A check still runs with repository access and is trusted code: containment covers the paths in the commit, ref tampering is detected with a before/after snapshot, and the commit runs with `core.hooksPath` pointed at an empty directory, but OS-level sandboxing is an explicit gap. Crash recovery and stale-Checkout cleanup become necessary.
