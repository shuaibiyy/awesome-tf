"""Regression tests for the advisory entry review."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from review_entries import MARKER, Entry, identity, main, parse, review_entries, review_submission

FIXTURES = Path(__file__).parent / "fixtures"
BASE = (FIXTURES / "entries_base.md").read_text()
HEAD = (FIXTURES / "entries_head.md").read_text()


class EntryTests(unittest.TestCase):
    def test_every_rule_against_the_fixture(self):
        added, findings = review_entries(BASE, HEAD)
        names = {entry.line: entry.name for entry in parse(HEAD)}
        self.assertEqual([entry.name for entry in added],
                         ["alpha again", "epsilon", "terraform-provider-box", "zeta", "zeta copy"])
        self.assertEqual([(finding.rule, names[finding.line]) for finding in findings], [
            ("changed-description", "alpha"),
            ("duplicate", "alpha again"),
            ("tracking-url", "epsilon"),
            ("tracking-url", "epsilon"),
            ("changed-link", "gamma"),
            ("same-name", "terraform-provider-box"),
            ("duplicate", "zeta copy"),
        ])

    def test_existing_problems_are_not_reported_again(self):
        self.assertEqual(review_entries(HEAD, HEAD), ([], []))
        moved = "\n".join(reversed(HEAD.splitlines()))
        self.assertEqual(review_entries(HEAD, moved), ([], []))

    def test_second_identical_copy_of_an_entry(self):
        line = "- [beta](https://beta.example/tool) - Prints a plan summary.\n"
        added, findings = review_entries(BASE, BASE + line)
        self.assertEqual(len(added), 1)
        self.assertEqual([finding.rule for finding in findings], ["duplicate"])

    def test_identity_keeps_meaningful_differences(self):
        for one, other in (
            ("https://play.example/app?id=one", "https://play.example/app?id=two"),
            ("https://github.com/example/mono/tree/main/a", "https://github.com/example/mono/tree/main/b"),
            ("https://one.example/", "https://two.example/"),
        ):
            with self.subTest(one=one):
                self.assertNotEqual(identity(one), identity(other))


class SubmissionTests(unittest.TestCase):
    def test_submissions(self):
        for case in json.loads((FIXTURES / "submissions.json").read_text()):
            with self.subTest(case["case"]):
                text = "- [tool](https://github.com/example/tool) - Lints modules."
                entry = Entry(3, "tool", "https://github.com/example/tool",
                              f"{text} {MARKER}" if case.get("marked") else text)
                findings = review_submission([entry], case["body"], case.get("author", "someone"))
                self.assertEqual([finding.rule for finding in findings], case["expected"])

    def test_our_own_template(self):
        template = (FIXTURES.parents[1] / "pull_request_template.md").read_text()
        entry = Entry(3, "tool", "https://github.com/example/tool", "- [tool](https://github.com/example/tool) - Lints modules.")
        for body, expected in ((template, ["affiliation"]), (template.replace("or none):", "or none): I maintain it."), [])):
            findings = review_submission([entry], body, "someone")
            self.assertEqual([finding.rule for finding in findings], expected)

    def test_changes_without_new_entries_need_no_disclosure(self):
        self.assertEqual(review_submission([], "", "someone"), [])


class EntrypointTests(unittest.TestCase):
    def test_submitted_text_cannot_add_commands_or_reach_the_summary(self):
        hostile = "- [x%0A::error::pwn <img>](https://beta.example/tool) - Same link as beta.\n"
        event = {"pull_request": {"body": None, "user": {"login": "someone"}}}
        with tempfile.TemporaryDirectory() as directory:
            event_path, summary = Path(directory, "event.json"), Path(directory, "summary.md")
            event_path.write_text(json.dumps(event))
            output = io.StringIO()
            with patch("sys.argv", ["review_entries.py", "base", "head", str(event_path)]), patch(
                "review_entries.subprocess.check_output",
                side_effect=lambda command: ("" if command[1] == "diff" else
                                             BASE if command[-1].startswith("base:") else BASE + hostile).encode(),
            ), patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary)}), \
                    contextlib.redirect_stdout(output):
                self.assertIsNone(main())
            self.assertIn("x%250A::error::pwn", output.getvalue())
            self.assertNotIn("%0A", output.getvalue())
            self.assertIn("affiliation 1, duplicate 1", summary.read_text())
            self.assertNotIn("pwn", summary.read_text())


if __name__ == "__main__":
    unittest.main()
