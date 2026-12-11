# Check profiles are resolved from trusted repo config

A Contract names a check profile; it never carries an executable command. `.living-repo.toml` at the repository root, read from the base HEAD, defines each profile as an argv array plus a timeout and optional protected paths. A missing or unknown profile fails closed before the contract is claimed, and the profile file is never writable.

Why: a contract may be authored from an untrusted source, so the command that judges a change must be reviewed code committed in the repository. An argv array avoids shell interpolation and makes the executed command exact.

Considered options: a raw check command in the contract (untrusted shell); `pyproject.toml` (natural only for Python repositories); a shell string in repo config (interpolation surface).

Consequences: requires `tomllib` (Python 3.11+, or the `tomli` backport); one command per profile, composed in a script when more is needed; protected paths get hard denylist privileges, and any claim intersecting them fails closed.
