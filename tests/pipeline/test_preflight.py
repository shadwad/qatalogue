"""make preflight: the hand-made inputs and the environment are checked before a build starts."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env

_env.init()
from pipeline.core import hand_inputs
from pipeline.scripts import preflight


class HandInputs(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="preflight-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def file(self, name, content):
        path = self.dir / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def test_the_project_inputs_are_well_formed(self):
        self.assertEqual(hand_inputs.problems(), [])

    def test_an_override_with_an_unknown_kind_is_named(self):
        bad = self.file("article_overrides.json", {"papers": {"W1": {"kind": "research"}, "W2": {"kind": "essay"}}})
        with mock.patch.object(hand_inputs, "OVERRIDES", bad):
            found = hand_inputs.problems()
        self.assertEqual(len(found), 1)
        self.assertIn("W2", found[0])

    def test_unreadable_json_and_a_bad_rule_are_named(self):
        taxonomy = self.file("taxonomy.json", {"topics": [{"id": "t", "subtopics": [{"id": "s", "rules": {"keywords": "(unclosed"}}]}]})
        merges = self.file("merges.json", "{not json")
        with mock.patch.object(hand_inputs, "TAXONOMY", taxonomy), mock.patch.object(hand_inputs, "MERGES", merges):
            found = hand_inputs.problems()
        self.assertTrue(any("t/s" in p and "regular expression" in p for p in found), found)
        self.assertTrue(any("merges.json" in p and "not valid JSON" in p for p in found), found)

    def test_a_malformed_alias_file_is_named_rather_than_ignored(self):
        aliases = self.file("institution_aliases.json", "[1, 2]")
        with mock.patch.dict(os.environ, {"INSTITUTION_ALIASES_PATH": str(aliases)}):
            found = hand_inputs.problems()
        self.assertTrue(any("institution_aliases.json" in p for p in found), found)


class Environment(unittest.TestCase):
    def test_a_placeholder_contact_address_stops_the_build(self):
        with mock.patch.dict(os.environ, {"POLITE_POOL_EMAIL": "you@example.org"}):
            found = preflight.environment_problems()
        self.assertTrue(any("POLITE_POOL_EMAIL" in p for p in found), found)

    def test_a_real_looking_address_passes(self):
        with mock.patch.dict(os.environ, {"POLITE_POOL_EMAIL": "someone@university.example"}):
            found = preflight.environment_problems()
        self.assertFalse(any("POLITE_POOL_EMAIL" in p for p in found), found)


if __name__ == "__main__":
    unittest.main()
