# Verified means a commit on a branch, never a merge

A successful run commits to `living/<contract-id>`, attaches evidence and a verdict bound to that commit, removes the Checkout, and keeps the branch. living-repo never merges or pushes; a human or RTGit's gate decides what lands. Contracts are processed serially, and an empty list is an explicit "nothing to do" outcome rather than a silent success.

Why: verification should not also be publication. Keeping the branch preserves the audit trail and lets the verdict point at a real commit; auto-merging would require a conflict policy and would amplify a bad verdict into the live branch.

Considered options: auto-merge once verified (fewer steps, larger blast radius); leaving the tree uncommitted (RTGit evidence requires a commit).

Consequences: someone must merge; branches accumulate until cleaned; signing is a documented gap, with `--no-sign` limited to development. The live repository's contract state also lags: it shows the contract claimed and `proposed` until the branch is merged, because the accept, completion, and verification transitions travel on the branch with the work commit. A failed run either releases the contract back to unassigned `proposed` or marks it `rejected`; either way it leaves no branch and no failure evidence unless `--keep-failed` is set.
