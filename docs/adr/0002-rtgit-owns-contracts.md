# RTGit owns the Contract; living-repo consumes it

RTGit, or CI acting through it, authors Contracts. living-repo derives a read-only WorkOrder from a Contract — adding the skill name and the check-profile name, which travel in a machine-readable block inside the contract's `--description` — and never creates contracts itself. The gateway therefore exposes the lifecycle (list, load, claim, accept, activate, evidence, complete, verify, reject, abandon, release), not creation; the in-memory client keeps a create helper purely as a test fixture.

Why: RTGit contracts are signed, committed, and claimable by other agents on other machines, so anything living-repo needs must be self-describing in the contract. A local sidecar keyed by contract id would lose the instructions on hand-off.

Considered options: a local sidecar (simpler, breaks hand-off); extending RTGit with native fields or claim types (cleaner long term, but an upstream change rather than a local one).

Consequences: the description becomes a structured payload with a human-readable wrapper; `RepoEvent` is deleted; `WorkOrder` is the canonical name for the local projection.
