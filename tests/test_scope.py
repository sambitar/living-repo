"""Tests for claims, glob matching, and repository path guards."""

import os
import tempfile
import unittest
from pathlib import Path

from living_repo.errors import ClaimError, ScopeError
from living_repo.scope import (
    ContractScope,
    build_scope,
    claim_targets_sensitive,
    glob_match,
    is_sensitive,
    literal_prefix,
    normalize_pattern,
    normalize_rel_path,
    parse_claims,
    patterns_overlap,
    resolve_within,
)


def _contract(*claims):
    return {"scope": {"claims": list(claims)}}


def _claim(pattern="src/**", mode="exclusive", resource_type="file_glob", claim_id="c1"):
    return {
        "claim_id": claim_id,
        "mode": mode,
        "resource": {"type": resource_type, "pattern": pattern},
        "purpose": "test",
    }


class GlobMatchTests(unittest.TestCase):
    def test_single_star_stays_inside_a_segment(self):
        self.assertTrue(glob_match("src/*.py", "src/app.py"))
        self.assertFalse(glob_match("src/*.py", "src/nested/app.py"))
        self.assertFalse(glob_match("src/*.py", "src/app.txt"))

    def test_double_star_crosses_segments(self):
        self.assertTrue(glob_match("src/**", "src/nested/deep/app.py"))
        self.assertTrue(glob_match("**/*.py", "app.py"))
        self.assertTrue(glob_match("**/*.py", "nested/app.py"))

    def test_question_mark_matches_one_character(self):
        self.assertTrue(glob_match("src/?", "src/a"))
        self.assertFalse(glob_match("src/?", "src/ab"))

    def test_root_star_does_not_reach_nested_paths(self):
        self.assertFalse(glob_match("*.py", "nested/app.py"))
        self.assertTrue(glob_match("*.py", "app.py"))


class ParseClaimsTests(unittest.TestCase):
    def test_exclusive_and_shared_are_writable(self):
        claims = parse_claims(
            _contract(
                _claim("src/**", mode="exclusive", claim_id="a"),
                _claim("docs/**", mode="shared", claim_id="b"),
            )
        )
        self.assertEqual(len(claims), 2)
        scope = build_scope(claims)
        self.assertEqual(scope.writable_paths, ("src/**", "docs/**"))
        self.assertEqual(scope.readable_paths, ("src/**", "docs/**"))

    def test_unknown_file_mode_fails_closed(self):
        with self.assertRaises(ClaimError):
            parse_claims(_contract(_claim(mode="read")))

    def test_non_file_claims_grant_nothing(self):
        claims = parse_claims(_contract(_claim(resource_type="api")))
        self.assertEqual(claims, ())
        scope = build_scope(claims)
        self.assertEqual(scope.writable_paths, ())
        self.assertEqual(scope.readable_paths, ())

    def test_missing_pattern_is_rejected(self):
        claim = {
            "claim_id": "c1",
            "mode": "exclusive",
            "resource": {"type": "file_glob"},
        }
        with self.assertRaises(ClaimError):
            parse_claims(_contract(claim))

    def test_scope_must_be_an_object(self):
        with self.assertRaises(ClaimError):
            parse_claims({"scope": []})

    def test_pattern_escape_is_rejected(self):
        with self.assertRaises(ClaimError):
            parse_claims(_contract(_claim("../outside.py")))


class NormalizeTests(unittest.TestCase):
    def test_relative_paths_are_normalized(self):
        self.assertEqual(normalize_rel_path("src/./app.py"), "src/app.py")
        self.assertEqual(normalize_rel_path("src\\app.py"), "src/app.py")

    def test_absolute_and_parent_paths_are_rejected(self):
        for bad in ("/etc/passwd", "../outside.py", "a/../../b"):
            with self.assertRaises(ScopeError):
                normalize_rel_path(bad)

    def test_invalid_paths_are_rejected(self):
        for bad in ("", ".", "a\x00b"):
            with self.assertRaises(ScopeError):
                normalize_rel_path(bad)

    def test_pattern_escapes_are_rejected(self):
        for bad in ("", "/etc/*", "../*", "."):
            with self.assertRaises(ClaimError):
                normalize_pattern(bad)


class SensitivePathTests(unittest.TestCase):
    def test_env_files_are_sensitive(self):
        for path in (".env", ".env.local", "app/.env", "config/.env.production"):
            self.assertTrue(is_sensitive(path), path)

    def test_key_files_are_sensitive(self):
        for path in ("deploy/server.pem", "keys/signing.key", "id_rsa", ".ssh/id_ed25519"):
            self.assertTrue(is_sensitive(path), path)

    def test_git_metadata_is_sensitive(self):
        for path in (".git/config", "sub/.git/HEAD", ".ssh/config"):
            self.assertTrue(is_sensitive(path), path)

    def test_ordinary_source_is_not_sensitive(self):
        for path in ("src/app.py", "src/identity.py", "docs/readme.md", "id_helpers.py"):
            self.assertFalse(is_sensitive(path), path)

    def test_repo_extensions_are_sensitive(self):
        self.assertTrue(is_sensitive("data/patients.csv", ("data/*.csv",)))
        self.assertFalse(is_sensitive("data/readme.md", ("data/*.csv",)))

    def test_claims_that_name_sensitive_paths_are_detected(self):
        for pattern in (".env", "**/.env", "config/*.pem", "keys/id_rsa", ".git/config", "id_*"):
            self.assertTrue(claim_targets_sensitive(pattern), pattern)

    def test_broad_claims_are_left_to_the_per_path_guard(self):
        for pattern in ("src/**", "src/*.py", "*", "**"):
            self.assertFalse(claim_targets_sensitive(pattern), pattern)

    def test_sensitive_claims_are_refused(self):
        with self.assertRaises(ClaimError):
            build_scope(parse_claims(_contract(_claim(".env"))))


class ProtectedPathTests(unittest.TestCase):
    def test_config_file_is_always_protected(self):
        with self.assertRaises(ClaimError):
            build_scope(parse_claims(_contract(_claim(".living-repo.toml"))))
        with self.assertRaises(ClaimError):
            build_scope(parse_claims(_contract(_claim("**"))))

    def test_overlapping_protected_path_is_refused(self):
        with self.assertRaises(ClaimError):
            build_scope(
                parse_claims(_contract(_claim("tests/**"))),
                protected_paths=("tests/**",),
            )

    def test_nested_protected_file_is_conservatively_refused(self):
        with self.assertRaises(ClaimError):
            build_scope(
                parse_claims(_contract(_claim("src/*.py"))),
                protected_paths=("src/secret.py",),
            )

    def test_disjoint_protected_path_is_allowed(self):
        scope = build_scope(
            parse_claims(_contract(_claim("src/**"))),
            protected_paths=("tests/**",),
        )
        self.assertEqual(scope.writable_paths, ("src/**",))


class ScopePermissionTests(unittest.TestCase):
    def test_write_and_read_permissions_respect_scope_and_secrets(self):
        scope = ContractScope(
            writable_paths=("src/**",),
            readable_paths=("src/**", "docs/**"),
        )
        self.assertTrue(scope.permits_write("src/app.py"))
        self.assertFalse(scope.permits_write("docs/readme.md"))
        self.assertFalse(scope.permits_write("src/.env"))
        self.assertTrue(scope.permits_read("docs/readme.md"))
        self.assertFalse(scope.permits_read("tests/test_app.py"))


class OverlapTests(unittest.TestCase):
    def test_literal_prefix(self):
        self.assertEqual(literal_prefix("src/*.py"), ("src",))
        self.assertEqual(literal_prefix(".env*"), ())
        self.assertEqual(literal_prefix("src/a/b.py"), ("src", "a", "b.py"))
        self.assertEqual(literal_prefix("**"), ())

    def test_patterns_overlap(self):
        self.assertFalse(patterns_overlap("src/**", "tests/**"))
        self.assertTrue(patterns_overlap("src/**", "src/app.py"))
        self.assertTrue(patterns_overlap("**", "docs/readme.md"))
        self.assertFalse(patterns_overlap("src/a/*.py", "src/b/x.py"))


class ResolveWithinTests(unittest.TestCase):
    def test_internal_path_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "app.py").write_text("x", encoding="utf-8")
            self.assertEqual(
                resolve_within(root, "pkg/app.py"),
                (root / "pkg" / "app.py").resolve(),
            )

    def test_parent_and_absolute_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in ("../secret", "/etc/passwd"):
                with self.assertRaises(ScopeError):
                    resolve_within(root, bad)

    def test_symlink_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            outside = Path(tmp) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            os.symlink(outside, root / "leak.txt")

            with self.assertRaises(ScopeError):
                resolve_within(root, "leak.txt")

    def test_internal_symlink_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real.txt").write_text("ok", encoding="utf-8")
            os.symlink("real.txt", root / "link.txt")

            self.assertEqual(resolve_within(root, "link.txt"), (root / "real.txt").resolve())


if __name__ == "__main__":
    unittest.main()
