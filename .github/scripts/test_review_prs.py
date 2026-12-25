"""Offline tests for the maintainer commands. Git is real; GitHub and the web are stand-ins."""
import argparse
import contextlib
from datetime import timedelta
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

import check_new_links
import review_prs
import review_report
from review_entries import parse
from review_model import CONCERN, UNKNOWN, VERIFIED, escape_markdown

README = """# List

## Tools

- [alpha](https://github.com/example/alpha) - Formats Terraform files.

## Learning

- [guide](https://guide.example) - Explains Terraform state.
"""
HOSTILE = ("- [beta](https://github.com/example/beta) - Prints </details><script>alert(1)</script> | "
           "[click](javascript:alert(1)) @everyone for each module.")
REPOSITORY = {"state": "ok", "name": "example/beta", "archived": False, "license": "MIT", "pushed": "2026-01-01T00:00:00Z",
              "commit": "d" * 40, "stars": 1, "releases": [], "readme": "# Beta\n\n## Install\n\n```\nterraform plan\n```\n",
              "readme_path": "README.md", "files": 3, "tests": 1, "terraform_files": 0, "examples": 0, "workflows": 0,
              "resources": []}
PAGE = {"state": "ok", "final": "https://site.example/tool", "title": "Tool", "mentions": 2, "text": "Terraform"}
DECISION = {"queue": "candidate", "action": "Merge.", "for": "Fills a gap.",
            "checks": {"purpose": {"status": "verified", "reason": "Lists changed modules."}}}


class Backlog(unittest.TestCase):
    """A repository with a few pull requests, reviewed from a temporary data directory."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.origin, self.data = Path(directory.name, "origin"), Path(directory.name, "data")
        self.git("init", "-q", "-b", "master", str(self.origin), where=directory.name)
        self.commit({"README.md": README, "lychee.toml": ""})
        self.root = self.git("rev-parse", "HEAD")
        self.pulls, self.runs, self.links, self.broken = {}, {}, {}, set()
        self.repository, self.reads = dict(REPOSITORY), []

        def record(name, value):
            def read(*arguments):
                self.reads.append((name, *arguments))
                return value()
            return read
        for target, name, value in (
            (review_prs, "open_pulls", lambda _: json.loads(json.dumps(self.pulls))),
            (review_prs, "workflow_runs", lambda *_: {number: self.runs.get(number, {}) for number in self.pulls}),
            (review_prs, "repository_facts", record("repository", lambda: self.repository)),
            (review_prs, "page_facts", record("page", lambda: PAGE)),
            (review_prs.shutil, "which", lambda _: "/bin/lychee"),
            (check_new_links, "extract_urls", lambda path, _: {entry.url for entry in parse(Path(path).read_text())}),
            (check_new_links, "broken_anchors", lambda *_: set()),
            (check_new_links, "check_urls", self.check_urls),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *arguments, where=None):
        # Background maintenance would still be writing while the directory is deleted.
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                   "-c", "gc.auto=0", "-c", "maintenance.auto=false", *arguments]
        return subprocess.run(command, cwd=where or self.origin, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "change")

    def check_urls(self, urls, _):
        self.reads.append(("links", *urls))
        return [f"{url}: 404" for url in urls if url in self.broken], []

    def open(self, number, files, body="I maintain it.", start=None):
        """Create or replace a pull request branch."""
        self.git("checkout", "-q", "-B", "work", start or self.root)
        self.commit(files)
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", f"refs/pull/{number}/head", head)
        self.git("checkout", "-q", "master")
        self.pulls[str(number)] = {
            "number": number, "title": "Add an entry", "body": body, "isDraft": False, "headRefOid": head,
            "url": f"https://github.com/example/list/pull/{number}", "createdAt": "2026-01-01T00:00:00Z",
            "author": {"login": "someone", "__typename": "User"}, "reviews": {"nodes": []}}

    def entry(self, line, section="## Tools\n\n"):
        return {"README.md": README.replace(section, section + line + "\n")}

    def review(self, *numbers, offline=False, refresh=False):
        self.reads.clear()
        review = review_prs.Review(argparse.Namespace(
            repository="example/list", data=str(self.data), offline=offline, refresh=refresh))
        review.mirror.remote = str(self.origin)
        return review.run(numbers)

    def decide(self, number, **fields):
        path = self.data / "decisions.json"
        decisions = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**decisions, str(number): {**DECISION, **fields}}))


class ReviewTests(Backlog):
    BETA = "- [beta](https://github.com/example/beta) - Prints which modules a change affects."
    GAMMA = "- [gamma](https://site.example/tool) - Prints changed modules for a pull request."

    def test_second_run_reads_nothing_again(self):
        self.open(1, self.entry(self.BETA))
        self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
        self.assertEqual(self.review()["1"]["changed"], ["new"])
        self.assertEqual({read[0] for read in self.reads}, {"repository", "page", "links"})
        for offline in (False, True):
            with self.subTest(offline=offline):
                records = self.review(offline=offline)
                self.assertEqual(self.reads, [])
                self.assertEqual([record["changed"] for record in records.values()], [[], []])
        self.assertEqual(records["1"]["items"][0]["checks"]["usability"]["status"], VERIFIED)

    def test_only_what_changed_is_named(self):
        self.open(1, self.entry(self.BETA))
        self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
        self.review()
        self.pulls["1"]["body"] = "I maintain it, and it is free."
        records = self.review()
        self.assertEqual((records["1"]["changed"], records["2"]["changed"]), (["description"], []))
        self.open(2, self.entry(self.GAMMA.replace("Prints", "Lists"), "## Learning\n\n"))
        records = self.review()
        self.assertEqual((records["1"]["changed"], records["2"]["changed"]),
                         (["similar submissions"], ["branch", "similar submissions"]))
        self.commit({"other.md": "x"})
        self.assertEqual(self.review()["1"]["changed"], ["base"])

    def test_closed_and_opened_since_the_last_run(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        del self.pulls["1"]
        self.open(2, self.entry(self.GAMMA))
        self.assertEqual(list(self.review()), ["2"])
        report = json.loads((self.data / "report/reviews.json").read_text())
        self.assertEqual(report["news"], {"added": ["2"], "closed": ["1"]})
        self.assertFalse((self.data / "report/pr/1.md").exists())

    def test_decision_is_kept_and_flagged_when_its_basis_moves(self):
        self.open(1, self.entry(self.BETA))
        self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
        self.review()
        self.decide(1, compared=[2])
        record = self.review()["1"]
        self.assertEqual((record["queue"], record["reconsider"]), ("candidate", []))
        self.assertEqual(record["items"][0]["checks"]["purpose"]["status"], VERIFIED)

        self.repository["archived"] = True
        self.open(2, self.entry(self.GAMMA.replace("Prints", "Lists"), "## Learning\n\n"))
        record = self.review(refresh=True)["1"]
        self.assertEqual(record["queue"], "candidate")
        self.assertEqual(record["reconsider"], [
            "the evidence about the project changed", "#2, which it was compared with, changed"])

        self.open(1, self.entry(self.BETA.replace("Prints", "Lists")))
        record = self.review()["1"]
        self.assertEqual(record["queue"], "incomplete")
        self.assertIn("the branch changed", record["reconsider"])
        self.assertEqual(record["items"][0]["checks"]["purpose"]["status"], UNKNOWN)

    def test_push_before_deciding_is_not_covered_by_the_decision(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        self.open(1, self.entry(self.BETA.replace("Prints", "Deletes")))
        self.decide(1)
        record = self.review()["1"]
        self.assertEqual((record["queue"], record["reconsider"]), ("incomplete", ["the branch changed"]))

    def test_conflict_is_reviewed_from_the_proposal(self):
        self.open(1, self.entry(self.BETA))
        self.commit(self.entry("- [other](https://github.com/example/other) - Something else landed first."))
        record = self.review()["1"]
        self.assertEqual((record["merge"], record["revision"]["merge"]), ("conflict", None))
        self.assertEqual([item["name"] for item in record["items"]], ["beta"])
        self.assertIn("merge result pending", (self.data / "report/pr/1.md").read_text())

    def test_links_master_already_removed_are_not_blamed_on_a_stale_branch(self):
        self.broken = {"https://guide.example"}
        self.open(1, self.entry(self.BETA))
        self.commit({"README.md": README.replace("- [guide](https://guide.example) - Explains Terraform state.\n", "")})
        record = self.review()["1"]
        self.assertEqual((record["merge"], record["links"]["status"], record["links"]["new"]), ("clean", "passed", 1))

    def test_change_already_on_master(self):
        self.open(1, self.entry(self.BETA))
        self.commit(self.entry(self.BETA))
        record = self.review()["1"]
        self.assertEqual((record["items"], record["queue"]), ([], "close"))

    def test_dead_link(self):
        self.broken = {"https://github.com/example/beta"}
        self.open(1, self.entry(self.BETA))
        record = self.review()["1"]
        self.assertEqual(record["links"]["failures"], ["https://github.com/example/beta: 404"])
        self.assertEqual(record["queue"], "incomplete")

    def test_missing_commits_are_a_gap(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        self.pulls["1"]["headRefOid"] = "e" * 40
        with patch.object(review_prs.Mirror, "update"):
            record = self.review()["1"]
        self.assertEqual((record["queue"], record["merge"]), ("incomplete", "unknown"))
        self.assertIn("The commits were not available, so nothing was reviewed.", record["gaps"])


class EvidenceTests(Backlog):
    def inspect(self, url, facts=None, error=None):
        store = review_prs.Store(self.data)
        name = "repository_facts" if review_prs.github_slug(url) else "page_facts"
        entry, = parse(f"## Tools\n- [beta]({url}) - Prints modules.")
        with patch.object(review_prs, name, side_effect=error, return_value=facts):
            return review_prs.Inspector(store)(entry)

    def test_repository_states(self):
        for change, status, text in (({}, VERIFIED, "Not archived"), ({"archived": True}, CONCERN, "archived"),
                                     ({"name": "example/new"}, CONCERN, "moved to example/new")):
            with self.subTest(change=change):
                result = self.inspect(f"https://github.com/example/beta{len(text)}",
                                      {**REPOSITORY, "name": f"example/beta{len(text)}", **change})["maintenance"]
                self.assertEqual(result["status"], status)
                self.assertIn(text, result["reason"])

    def test_missing_and_unreadable_are_different(self):
        for number, (facts, error, status) in enumerate((
                ({"state": "gone", "status": 404}, None, CONCERN), (None, review_prs.Unavailable("429"), UNKNOWN))):
            for url in (f"https://github.com/example/{number}", f"https://site.example/{number}"):
                with self.subTest(url=url):
                    self.assertEqual({check["status"] for check in self.inspect(url, facts, error).values()}, {status})

    def test_redirect_to_another_site(self):
        self.assertIn("redirects to other.example", self.inspect(
            "https://site.example/x", {**PAGE, "final": "https://other.example/"})["maintenance"]["reason"])

    def test_parent_readme_does_not_vouch_for_a_directory(self):
        result = self.inspect("https://github.com/example/beta/tree/main/terraform", REPOSITORY)
        self.assertEqual(result["usability"]["status"], UNKNOWN)

    def test_statuses_that_block_reading_are_not_absence(self):
        for status, expected in ((404, "gone"), (410, "gone"), (403, None), (429, None), (500, None)):
            with self.subTest(status=status), patch.object(review_prs, "fetch_page", return_value=(status, "", "")):
                page_facts = Backlog.original_page_facts
                if expected:
                    self.assertEqual(page_facts("https://site.example")["state"], expected)
                else:
                    self.assertRaises(review_prs.Unavailable, page_facts, "https://site.example")

    def test_only_https_is_read(self):
        self.assertRaises(review_prs.Unavailable, review_prs.fetch_page, "file:///etc/passwd")
        self.assertRaises(review_prs.Unavailable, review_prs.HttpsOnly().redirect_request,
                          urllib.request.Request("https://site.example"), None, 302, "", {}, "http://169.254.169.254/")

    def test_outage_keeps_older_evidence(self):
        store = review_prs.Store(self.data)
        store.evidence("page:x", lambda: {"state": "ok", "n": 1})
        later = review_prs.now() + timedelta(days=8)

        def fail():
            raise review_prs.Unavailable("down")
        with patch.object(review_prs, "now", return_value=later):
            self.assertEqual(review_prs.Store(self.data).evidence("page:x", fail)["value"], {"state": "ok", "n": 1})
            self.assertEqual(review_prs.Store(self.data).evidence("page:x", lambda: {"state": "ok", "n": 2})["value"]["n"], 2)


Backlog.original_page_facts = staticmethod(review_prs.page_facts)


class WorkflowTests(unittest.TestCase):
    def test_runs_that_never_started(self):
        run = {"id": 1, "html_url": "", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-31T00:00:05Z",
               "conclusion": "failure", "status": "completed"}
        for change, jobs, expected in (({}, 0, "expired"), ({"updated_at": "2026-01-08T00:00:00Z"}, 0, "cancelled"),
                                       ({}, 2, "failure"), ({"conclusion": "action_required"}, 0, "approval"),
                                       ({"conclusion": None, "status": "queued"}, 0, "queued")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory, \
                    patch.object(review_prs, "api", return_value={"total_count": jobs}):
                state = review_prs.describe_run({**run, **change}, "example/list", review_prs.Store(directory))
                self.assertEqual(state["state"], expected)
                self.assertEqual(state.get("deadline"), "2026-01-31T00:00:00+00:00" if expected == "approval" else None)

    def test_cancelled_duplicate_does_not_hide_a_green_run(self):
        run = {"id": 1, "name": "checks", "head_sha": "a", "html_url": "", "status": "completed", "updated_at": ""}
        runs = [{**run, "conclusion": "cancelled", "created_at": "2026-01-01T00:00:09Z"},
                {**run, "conclusion": "success", "created_at": "2026-01-01T00:00:01Z"}]
        pulls = {"1": {"headRefOid": "a", "createdAt": "2026-01-01T00:00:00Z"}}
        for batch in (runs, runs[::-1]):
            with patch.object(review_prs, "api", return_value={"workflow_runs": batch}):
                self.assertEqual(review_prs.workflow_runs("example/list", pulls, None)["1"]["checks"]["state"], "success")

    def test_approval_of_an_older_commit_is_not_current(self):
        pull = {"headRefOid": "new", "author": {"login": "someone"}, "reviews": {"nodes": [
            {"author": {"login": "someone"}, "state": "APPROVED", "submittedAt": "2026-01-02", "commit": {"oid": "new"}},
            {"author": {"login": "maintainer"}, "state": "APPROVED", "submittedAt": "2026-01-01", "commit": {"oid": "old"}}]}}
        review = review_prs.human_review(pull)
        self.assertEqual((review["by"], review["current"]), ("maintainer", False))


class DecisionTests(unittest.TestCase):
    def test_each_queue_needs_its_explanation(self):
        for decision, lacking in (({"queue": "maybe"}, "queue"), ({"queue": "final"}, "action"),
                                  ({"queue": "changes", "action": "x"}, "draft"), ({"queue": "close", "action": "x"}, "reopen"),
                                  ({"queue": "judgment", "action": "x", "for": "x", "against": "x"}, "question"),
                                  ({"queue": "incomplete", "action": "x", "who": "x"}, "missing")):
            with self.subTest(decision=decision):
                self.assertIn(lacking, review_prs.invalid_decision(decision))
        self.assertIsNone(review_prs.invalid_decision(DECISION))


class ReportTests(Backlog):
    class Tags(HTMLParser):
        def __init__(self, text):
            super().__init__()
            self.found = []
            self.feed(text)

        def handle_starttag(self, tag, attributes):
            self.found.append((tag, dict(attributes)))

    def test_submitted_text_is_inert_everywhere(self):
        self.open(1, self.entry(HOSTILE))
        self.pulls["1"]["title"] = "<img src=x onerror=alert(1)> | ::error::x"
        self.review()
        report = self.data / "report"
        tags = self.Tags((report / "index.html").read_text()).found
        self.assertEqual([name for name, _ in tags].count("script"), 1)
        self.assertNotIn("img", [name for name, _ in tags])
        for _, attributes in tags:
            self.assertFalse([name for name in attributes if name.startswith("on")])
            self.assertTrue(attributes.get("href", "https://").startswith("https://"))
        for name in ("index.md", "pr/1.md"):
            text = (report / name).read_text()
            for raw in ("<script", "<img", "](javascript", "@everyone"):
                self.assertNotIn(raw, text)
        self.assertNotIn("alert", (report / "summary.md").read_text())
        rows = [line for line in (report / "index.md").read_text().splitlines() if "/pull/1)" in line]
        self.assertTrue(all(line.replace("\\|", "").count("|") == 13 for line in rows if "details" in line))

    def test_every_pull_request_is_in_exactly_one_queue(self):
        for number in (1, 2, 3):
            self.open(number, self.entry(f"- [n{number}](https://github.com/example/n{number}) - Prints which modules changed."))
        self.review()
        self.decide(2)
        records = self.review()
        placed = [record["number"] for _, _, groups in review_report.arranged(records)
                  for members in groups.values() for record in members]
        self.assertEqual(sorted(placed), [1, 2, 3])

    def test_deadlines_are_shown_in_new_york_time_soonest_first(self):
        for number, deadline in ((1, "2026-07-02T03:00:00+00:00"), (2, "2026-01-02T03:00:00+00:00")):
            self.open(number, self.entry(f"- [n{number}](https://github.com/example/n{number}) - Prints which modules changed."))
            self.runs[str(number)] = {"check": {"state": "approval", "deadline": deadline, "url": "", "created": ""}}
        self.review()
        text = (self.data / "report/index.md").read_text()
        self.assertLess(text.index("Jan 1, 10:00 PM"), text.index("Jul 1, 11:00 PM"))

    def test_links_cannot_escape_markdown(self):
        self.assertEqual(review_report.link("x", "javascript:alert(1)"), "x")
        self.assertNotIn(")", review_report.safe_url("https://a.example/x)y"))
        self.assertNotIn("\n", escape_markdown("a\n# b"))
        self.assertEqual(review_report.fenced("a\n````\n<b>"), ["`````text", "a", "````", "<b>", "`````", ""])


if __name__ == "__main__":
    unittest.main()
