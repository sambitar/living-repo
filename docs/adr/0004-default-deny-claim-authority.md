# Default-deny claim authority

Write authority comes only from RTGit file claims whose mode is explicitly write-capable; claims with unknown modes and non-file claim types grant no write authority, and a contract containing an unknown mode is refused rather than warned about. All recognized file claims still grant read access.

Why: a mislabeled or newly introduced claim mode must not silently widen the set of files a worker can change. Failing closed keeps the scope-locked guarantee true as RTGit's vocabulary evolves.

Considered options: treating every `file_glob` claim as writable (simple, but a read claim would authorize writes); warning on unknown modes (the write still happens).

Consequences: the write-capable modes must be confirmed against RTGit's schema and kept in sync; new modes stay non-writable until added deliberately. Read access is bounded too: sensitive paths are refused before claim, and the volume of file content handed to a worker is capped and any skipped binary is reported rather than hidden.
