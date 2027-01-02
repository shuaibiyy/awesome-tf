"""Tests for the review record: what changed, what is known, and what is still a judgment."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from review_entries import assess, main, summarize
from review_model import (
    CONCERN, ENTRY_CHECKS, NOT_APPLICABLE, QUESTIONS, UNKNOWN, VERIFIED, digest, lenses, problems)

BASE = """# List

## CI

- [checker-action](https://github.com/example/checker-action) - Runs checks on pull requests.

## Tools

- [alpha](https://github.com/example/alpha) - Formats Terraform files.
- [plan-viewer](https://github.com/example/plan-viewer) - Shows a Terraform plan as a tree.
- [retired](https://github.com/example/retired) - Lints modules.

## Community providers

- [terraform-provider-box](https://github.com/example/terraform-provider-box) - Manages Box folders.
"""
BODY = "I maintain this tool."
PASSED = {"status": "passed", "failures": [], "review": []}


def changed(diff):
    """Describe a diff the way changed_files does. Reading it from git is tested with the maintainer commands."""
    names = {name: ["100644", "100644", "0" * 40, digest(diff), "M"] for name in re.findall(r"^\+\+\+ b/(.+)$", diff, re.M)}
    return names and {"files": names, "diff": diff, "workflows": diff if ".github/workflows/" in diff else ""}


def review(head, body=BODY, diff="", **options):
    options.setdefault("links", PASSED)
    submission = {"number": 7, "title": "Update", "url": "https://github.com/example/list/pull/7", "body": body,
                  "author": "someone", "draft": False, "base": "a" * 40, "head": "b" * 40, "merge": "c" * 40}
    return assess(submission, BASE, head, changed(diff), **options)


def add(line, section="## Tools\n\n"):
    return BASE.replace(section, section + line + "\n")


def rules(record):
    return sorted(finding["rule"] for finding in record["findings"])


class ChangeTests(unittest.TestCase):
    def assert_changes(self, head, expected, expected_rules, **options):
        record = review(head, **options)
        self.assertEqual([(item["change"], item["name"]) for item in record["items"]], expected)
        self.assertEqual(rules(record), expected_rules)
        self.assertEqual(problems(record), [])
        return record

    def test_no_prompt_still_leaves_judgment_unknown(self):
        record = self.assert_changes(add("- [beta](https://github.com/example/beta) - Prints which modules a change affects."),
                                     [("added", "beta")], [])
        checks = record["items"][0]["checks"]
        for name in ("purpose", "value", "usability", "accuracy", "maintenance", "disclosure"):
            self.assertEqual(checks[name]["status"], UNKNOWN, name)
        self.assertIn("That is not a recommendation", summarize(record))
        self.assertIn("record its purpose and value", record["next"]["action"])

    def test_edited_description_is_not_a_new_project(self):
        record = self.assert_changes(BASE.replace("Formats Terraform files.", "Formats Terraform and Packer files."),
                                     [("edited", "alpha")], ["changed-description"], body="")
        self.assertEqual(record["items"][0]["checks"]["accuracy"]["status"], CONCERN)
        self.assertEqual(record["items"][0]["checks"]["disclosure"]["status"], NOT_APPLICABLE)
        self.assertIn("Formats Terraform files.", record["items"][0]["was"]["text"])

    def test_section_move(self):
        line = "- [alpha](https://github.com/example/alpha) - Formats Terraform files.\n"
        head = BASE.replace(line, "").replace("## CI\n\n", "## CI\n\n" + line)
        record = self.assert_changes(head, [("moved", "alpha")], [], body="")
        self.assertEqual((record["items"][0]["was"]["section"], record["items"][0]["section"]), ("Tools", "CI"))

    def test_removal(self):
        record = self.assert_changes("".join(line for line in BASE.splitlines(True) if "retired" not in line),
                                     [("removed", "retired")], [], body="")
        self.assertEqual(record["items"][0]["checks"]["maintenance"]["status"], UNKNOWN)

    def test_duplicate_made_by_editing_another_row(self):
        head = BASE.replace("https://github.com/example/retired", "https://github.com/example/alpha.git")
        self.assert_changes(head, [("relinked", "retired")], ["changed-link", "duplicate"], body="")

    def test_added_entries_that_are_already_listed(self):
        record = self.assert_changes(
            add("- [alpha](https://www.github.com/Example/Alpha/) - Formats all of your Terraform files.\n"
                "- [viewer](https://github.com/example/plan-viewer?ref=x) - Shows a plan as a tree.", "## CI\n\n"),
            [("added", "alpha"), ("added", "viewer")], ["bundle", "duplicate", "duplicate", "tracking-url"],
            body="I maintain alpha and viewer.")
        self.assertEqual([item["checks"]["value"]["status"] for item in record["items"]], [CONCERN, CONCERN])

    def test_each_entry_keeps_its_own_outcome(self):
        record = self.assert_changes(
            add("- [beta](https://github.com/example/beta) - The ultimate tool for module graphs in teams.\n"
                "- [gamma](https://github.com/example/gamma) - Writes changelogs for module releases."),
            [("added", "beta"), ("added", "gamma")], ["bundle", "promotional"], body="I maintain beta and gamma.")
        self.assertEqual([item["checks"]["accuracy"]["status"] for item in record["items"]], [CONCERN, UNKNOWN])

    def test_wording_and_placement(self):
        for line, rule in (
            ("- [beta](https://github.com/example/beta) - Successor to the archived alpha for formatting files.", "comparative"),
            ("- [beta](https://github.com/example/beta) - Agentic formatting for every Terraform team.", "promotional"),
            ("- [beta](https://github.com/example/beta) - Visualize Terraform plans.", "thin"),
            ("- [beta](https://github.com/example/beta) - GitHub Action that comments on module changes.", "section"),
            ("- [terraform-provider-cup](https://github.com/example/terraform-provider-cup) - Manages every cup you own.", "section"),
            ("- [Beta Academy](https://beta-academy.example/errors/state-lock) - Explains how to clear a state lock.", "site-name"),
        ):
            with self.subTest(line=line):
                self.assertEqual(rules(review(add(line))), [rule])

    def test_project_that_the_description_leaves_out(self):
        lines = ("- [beta](https://github.com/example/beta) - Prints which modules a change affects.\n"
                 "- [Gamma guide](https://github.com/example/gamma) - Writes changelogs for module releases.")
        for body, expected in (("I maintain beta.", ["Gamma guide"]), ("I maintain beta and github.com/example/gamma.", []),
                               ("I maintain beta, see the site.", ["Gamma guide"])):
            with self.subTest(body=body):
                record = review(add(lines), body)
                self.assertEqual([item["name"] for item in record["items"] if item["checks"]["value"]["status"] == CONCERN], expected)
                self.assertIn("bundle", rules(record))

    def test_site_root_that_the_description_leaves_out(self):
        lines = ("- [beta](https://github.com/example/beta) - Prints which modules a change affects.\n"
                 "- [Delta](https://delta.example/) - Writes changelogs for module releases.")
        for body, expected in (("I maintain beta.", 1), ("I maintain beta and delta.example.", 0)):
            with self.subTest(body=body):
                self.assertEqual(rules(review(add(lines), body)).count("unmentioned"), expected)

    def test_shortened_link(self):
        self.assertEqual(rules(review(add("- [beta](https://bit.ly/beta) - Prints which modules a change affects."))), ["tracking-url"])

    def test_maintainers_do_not_decide_on_their_own_submission(self):
        head = add("- [beta](https://github.com/example/beta) - Prints which modules a change affects.")
        for association, expected in (("COLLABORATOR", ["maintainer"]), ("FIRST_TIME_CONTRIBUTOR", []), (None, [])):
            with self.subTest(association=association):
                record = assess({"author": "someone", "body": BODY, "association": association}, BASE, head)
                self.assertEqual(rules(record), expected)

    def test_kinds_of_project(self):
        for line, section, expected in (
            ("[terraform-provider-cup](https://github.com/example/x) - Manages cups.", "Community providers", ["Provider"]),
            ("[vpc](https://github.com/example/vpc) - Reusable VPC.", "Community Modules", ["Module"]),
            ("[course](https://course.example) - Lessons with AI hints.", "Learning and Studying", ["Learning resource"]),
            ("[beta](https://github.com/example/beta) - Formats files.", "Tools", ["Developer tool"]),
            ("[beta](https://github.com/example/beta) - Lints files in the editor.", "VS Code Extensions",
             ["Editor extension", "Security and policy"]),
            ("[beta](https://beta.example) - Draws a plan as a diagram.", "Tools",
             ["Hosted or commercial service", "Visualization"]),
            ("[beta](https://github.com/example/beta) - MCP server that estimates costs.", "Tools", ["Cost", "AI-assisted"]),
        ):
            with self.subTest(line=line):
                self.assertEqual(lenses(section, line[1:line.index("]")], line[line.index("(") + 1:line.index(")")], line), expected)

    def test_page_with_its_own_name_is_fine(self):
        for line in ("- [State locks](https://beta-academy.example/errors/state-lock) - Explains how to clear a state lock.",
                     "- [Beta Academy](https://beta-academy.example/) - Explains how to clear a state lock."):
            with self.subTest(line=line):
                self.assertEqual(rules(review(add(line))), [])

    def test_free_provider_of_a_paid_service(self):
        line = "- [terraform-provider-cup](https://github.com/example/terraform-provider-cup) - Manages cups and saucers in Cup."
        record = review(add(line, "## Community providers\n\n"), "I work at Cup. The service has paid plans from $9.")
        self.assertEqual(rules(record), [])
        self.assertIn("service behind the provider", record["items"][0]["checks"]["disclosure"]["reason"])

    def test_change_that_master_already_has(self):
        record = self.assert_changes(BASE, [], [], body="")
        self.assertIn("already has this change", record["next"]["action"])
        self.assertIn("Merging this changes nothing.", record["gaps"])


class QuestionTests(unittest.TestCase):
    def test_every_check_answers_one_question(self):
        self.assertEqual(sorted(name for names in QUESTIONS.values() for name in names), sorted(ENTRY_CHECKS))


class FileTests(unittest.TestCase):
    PINNED = ("--- a/.github/workflows/x.yml\n+++ b/.github/workflows/x.yml\n@@ -1 +1 @@\n"
              f"-      - uses: example/action@{'1' * 40} # v1\n+      - uses: example/action@{'2' * 40} # v2\n")

    def test_action_update_gets_maintenance_checks(self):
        item, = review(BASE, "", self.PINNED)["items"]
        self.assertEqual({name: result["status"] for name, result in item["checks"].items()}, {
            "scope": UNKNOWN, "pinning": UNKNOWN, "privileges": VERIFIED, "compatibility": UNKNOWN})

    def test_weaker_workflows_are_flagged(self):
        for old, new, name in (("2" * 40 + " # v2", "v2", "pinning"),
                               (" # v2\n", " # v2\n+  pull_request_target:\n", "privileges"),
                               (" # v2\n", " # v2\n+  contents: write\n", "privileges")):
            with self.subTest(new=new):
                item, = review(BASE, "", self.PINNED.replace(old, new))["items"]
                self.assertEqual(item["checks"][name]["status"], CONCERN)

    def test_action_update_that_changes_more_is_not_routine(self):
        for old, new in ((" # v2\n", " # v2\n-        if: github.event_name == 'push'\n"),
                         (f"+      - uses: example/action@{'2' * 40}", f"+      - uses: evil/action@{'2' * 40}")):
            with self.subTest(new=new):
                item, = review(BASE, "", self.PINNED.replace(old, new))["items"]
                self.assertEqual(item["checks"]["privileges"]["status"], UNKNOWN)

    def test_text_outside_the_entries(self):
        for old, new in (("# List\n", "# List\n\nRead [this](https://spam.example) first.\n"), ("## CI\n", "## CI/CD\n"),
                         ("## CI\n", "1. [paid](https://spam.example) - Buy.\n\n## CI\n")):
            with self.subTest(new=new):
                items = review(BASE.replace(old, new), "")["items"]
                self.assertIn("README text", [item["name"] for item in items])

    def test_reordering_is_a_change(self):
        lines = BASE.splitlines(True)
        head = "".join([*lines[:8], lines[9], lines[8], *lines[10:]])
        record = review(head, "")
        self.assertEqual([item["text"] for item in record["items"]], ["The order of other lines changes"])
        other = review("".join([*lines[:9], lines[10], lines[9], *lines[11:]]), "")
        self.assertNotEqual(record["items"][0]["digest"], other["items"][0]["digest"])
        both = review(head.replace("## Tools\n\n", "## Tools\n\n- [beta](https://beta.example) - Prints which modules a change affects.\n"))
        self.assertEqual([item["name"] for item in both["items"]], ["beta", "README text"])
        self.assertEqual([item["text"] for item in review(BASE + "\n", "")["items"]], ["Only spacing changes"])

    def test_unusable_link_is_not_an_entry(self):
        for line in ("- [beta](https://[evil) - Prints modules.", "- [" + "x" * 5000 + "](https://a.example) - Prints modules."):
            record = review(add(line), "")
            self.assertEqual([item["name"] for item in record["items"]], ["README text"])


class ComparisonTests(unittest.TestCase):
    LINE = "- [tree](https://github.com/example/tree) - Draws a Terraform plan as a tree in the browser."

    def test_not_compared_is_not_the_same_as_no_match(self):
        self.assertIsNone(review(add(self.LINE))["items"][0]["closest"]["pulls"])
        self.assertIn("Other open pull requests were not compared.", review(add(self.LINE))["gaps"])
        compared = review(add(self.LINE), rivals=[])
        self.assertEqual(compared["items"][0]["closest"]["pulls"], [])
        self.assertNotIn("Other open pull requests were not compared.", compared["gaps"])

    def test_closest_entries_on_master_and_in_other_pulls(self):
        rival = {"name": "peek", "url": "https://peek.example", "where": "#9", "section": "Tools",
                 "text": "- [peek](https://peek.example) - Terminal view of a plan tree."}
        closest = review(add(self.LINE), rivals=[rival])["items"][0]["closest"]
        self.assertEqual(closest["master"][0]["name"], "plan-viewer")
        self.assertEqual(closest["pulls"][0]["where"], "#9")

    def test_small_section_brings_entries_that_share_no_words(self):
        platforms = BASE + "\n## Platforms\n\n- [anvil](https://anvil.example) - Unified workflow.\n"
        head = platforms + "- [brick](https://brick.example) - Hosted runs with policy gates for every team.\n"
        submission = {"author": "someone", "body": BODY}
        record = assess(submission, platforms, head)
        self.assertEqual(record["items"][0]["closest"]["master"][0]["name"], "anvil")


class IncompleteTests(unittest.TestCase):
    LINE = "- [beta](https://github.com/example/beta) - Prints which modules a change affects."

    def test_link_results_are_not_overstated(self):
        for links, status in ((None, UNKNOWN), ({**PASSED, "status": "incomplete"}, UNKNOWN),
                              ({**PASSED, "status": "review"}, UNKNOWN), ({**PASSED, "status": "failed"}, CONCERN),
                              (PASSED, VERIFIED)):
            with self.subTest(links=links):
                self.assertEqual(review(add(self.LINE), links=links)["items"][0]["checks"]["placement"]["status"], status)

    def test_conflict_is_a_partial_review(self):
        record = review(add(self.LINE), conflict=True)
        self.assertEqual(record["merge"], "conflict")
        self.assertEqual(record["items"][0]["checks"]["placement"]["status"], UNKNOWN)
        self.assertIn("rebase", record["next"]["action"])

    def test_malformed_records_are_reported(self):
        record = review(add(self.LINE))
        record["items"][0]["checks"]["purpose"]["status"] = "fine"
        del record["items"][0]["checks"]["value"]
        self.assertEqual(len(problems(record)), 2)


class SummaryTests(unittest.TestCase):
    def test_failed_link_check_still_produces_the_checklist(self):
        event = {"pull_request": {"number": 7, "body": BODY, "draft": True, "user": {"login": "someone"}}}
        head = add("- [beta](https://github.com/example/beta) - Prints which modules a change affects.")
        with tempfile.TemporaryDirectory() as directory:
            event_path, summary = Path(directory, "event.json"), Path(directory, "summary.md")
            event_path.write_text(json.dumps(event))
            with patch("sys.argv", ["review_entries.py", "base", "head", str(event_path)]), patch(
                "review_entries.subprocess.check_output",
                side_effect=lambda command: ("" if command[1] == "diff" else
                                             BASE if command[-1].startswith("base:") else head).encode(),
            ), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary), "LINK_CHECK": "failure"}), \
                    contextlib.redirect_stdout(io.StringIO()):
                main()
            text = summary.read_text()
        self.assertIn("**Next:** Ask for a fix for the failed link check.", text)
        self.assertIn("This pull request is a draft.", text)
        self.assertIn("`beta`", text)

    def test_submitted_text_is_inert(self):
        for name in ("a`b", "<img src=x>", "x|y", "%0A::error::x", "\u202eevil"):
            with self.subTest(name=name):
                record = review(add(f"- [{name}](https://github.com/example/beta) - Prints <script>alert(1)</script> for modules."))
                text = summarize(record)
                self.assertEqual(len(record["items"]), 1)
                self.assertNotIn(name, text)
                self.assertNotIn("alert", text)


if __name__ == "__main__":
    unittest.main()
