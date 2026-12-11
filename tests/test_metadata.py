"""Tests for the living-repo metadata block embedded in a contract description."""

import unittest

from living_repo.errors import MetadataError
from living_repo.metadata import ContractMetadata, parse_metadata

GOOD = """\
Fix the failing test.

```living-repo
{"v": 1, "skill": "test_healer", "check_profile": "unit"}
```

The unit profile is the acceptance check.
"""


def _block(payload: str) -> str:
    return f"```living-repo\n{payload}\n```\n"


class ParseMetadataTests(unittest.TestCase):
    def test_parses_metadata_with_prose_around_it(self):
        metadata = parse_metadata(GOOD)
        self.assertEqual(
            metadata,
            ContractMetadata(skill="test_healer", check_profile="unit", v=1),
        )

    def test_other_fences_are_ignored(self):
        description = (
            "Explain.\n\n```json\n{\"example\": true}\n```\n\n"
            + _block('{"v": 1, "skill": "doc_syncer", "check_profile": "docs"}')
        )
        self.assertEqual(parse_metadata(description).skill, "doc_syncer")

    def test_missing_block_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata("No metadata here.")

    def test_duplicate_blocks_are_rejected(self):
        description = _block('{"v": 1, "skill": "a", "check_profile": "b"}') * 2
        with self.assertRaises(MetadataError):
            parse_metadata(description)

    def test_unterminated_block_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata('```living-repo\n{"v": 1}\n')

    def test_invalid_json_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": 1,'))

    def test_non_object_json_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block("[1, 2, 3]"))

    def test_wrong_version_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": 2, "skill": "a", "check_profile": "b"}'))

    def test_boolean_version_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": true, "skill": "a", "check_profile": "b"}'))

    def test_missing_skill_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": 1, "check_profile": "unit"}'))

    def test_invalid_skill_name_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": 1, "skill": "bad-name", "check_profile": "unit"}'))

    def test_invalid_profile_name_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(_block('{"v": 1, "skill": "test_healer", "check_profile": "../x"}'))

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(MetadataError):
            parse_metadata(
                _block('{"v": 1, "skill": "a", "check_profile": "b", "extra": 1}')
            )


if __name__ == "__main__":
    unittest.main()
