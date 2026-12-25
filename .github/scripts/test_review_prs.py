"""Offline tests for the maintainer commands. Git is real; GitHub and the web are stand-ins."""
import argparse
import contextlib
from datetime import timedelta
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.request

import check_new_links
import review_decisions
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
              "commit": "d" * 40, "stars": 1, "fork": None, "releases": [], "readme": "# Beta\n\n## Install\n\n```\nterraform plan\n```\n",
              "readme_path": "README.md", "files": 3, "tests": 1, "terraform_files": 0, "examples": 0, "workflows": 0,
              "resources": []}
PAGE = {"state": "ok", "final": "https://site.example/tool", "title": "Tool", "mentions": 2, "length": 900,
        "dated": None, "repositories": [], "documentation": None}
DECISION = {"outcome": "accept", "recommendation": "Include it.", "action": "Merge.", "for": "Fills a gap.",
            "against": "It is new.", "checks": {name: {"status": "verified", "reason": reason} for name, reason in (
                ("purpose", "Lists changed modules."), ("value", "Nothing else does."), ("usability", "Ran it."))}}
GREEN = {"check": {"state": "success", "url": "", "created": ""}}


# The settings and hooks of whoever runs the tests must not take part in them, and neither must Actions.
ALONE = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_ACTIONS": ""}


class Backlog(unittest.TestCase):
    """A repository with a few pull requests, reviewed from a temporary data directory."""

    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.enterClassContext(patch.dict(os.environ, ALONE))
        builder = cls()
        builder.origin = cls.template = Path(directory.name, "origin")
        builder.git("init", "-q", "-b", "master", str(builder.origin), where=directory.name)
        builder.commit({"README.md": README, "lychee.toml": ""})
        cls.root = builder.git("rev-parse", "HEAD")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.origin, self.data = Path(directory.name, "origin"), Path(directory.name, "data")
        shutil.copytree(self.template, self.origin)
        self.pulls, self.runs, self.links, self.broken = {}, {}, {}, set()
        self.repository, self.reads = dict(REPOSITORY), []

        def projects(slugs, _):
            self.reads.append(("repository", *slugs))
            return {slug: self.repository for slug in slugs}

        def page(url):
            self.reads.append(("page", url))
            return PAGE
        for target, name, value in (
            (review_prs, "open_pulls", lambda _: json.loads(json.dumps(self.pulls))),
            (review_prs, "workflows", lambda pull: self.runs.get(str(pull["number"]), {})),
            (review_prs, "read_projects", projects),
            (review_prs, "page_facts", page),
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
        return [f"{url}: Rejected status code: 404 Not Found" for url in urls if url in self.broken], []

    def open(self, number, files, body="I maintain it.", start=None):
        """Create or replace a pull request branch."""
        self.git("checkout", "-q", "-B", "work", start or self.root)
        self.commit(files)
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", f"refs/pull/{number}/head", head)
        self.git("checkout", "-q", "master")
        self.pulls[str(number)] = {
            "number": number, "title": "Add beta and gamma", "body": body, "isDraft": False, "headRefOid": head,
            "url": f"https://github.com/example/list/pull/{number}", "createdAt": "2026-01-01T00:00:00Z",
            "author": {"login": "someone", "__typename": "User"}, "reviews": {"nodes": []}}

    def entry(self, line, section="## Tools\n\n"):
        return {"README.md": README.replace(section, section + line + "\n")}

    def review(self, offline=False, refresh=False):
        self.reads.clear()
        review = review_prs.Review(argparse.Namespace(
            repository="example/list", data=str(self.data), offline=offline, refresh=refresh))
        review.mirror.remote = str(self.origin)
        return review.run()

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

    def test_push_before_deciding_is_not_covered_by_the_decision(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        self.open(1, self.entry(self.BETA.replace("Prints", "Deletes")))
        self.decide(1)
        record = self.review()["1"]
        self.assertEqual((record["blockers"][0], record["reconsider"]),
                         ("reevaluate", ["the proposed text or files for beta changed"]))

    def test_conflict_is_reviewed_from_the_proposal(self):
        self.open(1, self.entry(self.BETA))
        self.commit(self.entry("- [other](https://github.com/example/other) - Something else landed first."))
        record = self.review()["1"]
        self.assertEqual((record["merge"], record["revision"]["merge"]), ("conflict", None))
        self.assertEqual([item["name"] for item in record["items"]], ["beta"])
        self.assertIn("merge result pending", (self.data / "report/pr/1.md").read_text())

    def test_conflict_is_compared_with_the_current_list(self):
        self.open(1, self.entry(self.BETA))
        self.commit({"README.md": README.replace("[alpha](https://github.com/example/alpha)", "[omega](https://omega.example)")})
        self.review()
        self.decide(1)
        record = self.review()["1"]
        self.assertEqual((record["merge"], record["reconsider"]), ("conflict", []))
        self.assertEqual([other["name"] for other in record["items"][0]["closest"]["master"]], ["omega"])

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
        self.assertEqual((record["items"], record["outcome"]), ([], None))
        self.assertIn("then close", record["next"]["action"])

    def test_dead_link(self):
        self.broken = {"https://github.com/example/beta"}
        self.open(1, self.entry(self.BETA))
        record = self.review()["1"]
        self.assertEqual(record["links"]["failures"], ["https://github.com/example/beta: Rejected status code: 404 Not Found"])
        self.assertEqual(record["blockers"], ["review"])

    def test_missing_commits_are_a_gap(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        self.pulls["1"]["headRefOid"] = "e" * 40
        with patch.object(review_prs.Mirror, "update"):
            record = self.review()["1"]
        self.assertEqual((record["blockers"], record["merge"]), (["review"], "unknown"))
        self.assertIn("Unavailable: the commits were not available", record["gaps"][0])

    def test_one_bad_submission_does_not_stop_the_others(self):
        self.open(1, self.entry(self.BETA))
        self.git("checkout", "-q", "-B", "work", self.root)
        self.git("rm", "-q", "README.md")
        self.git("commit", "-q", "-m", "delete")
        self.git("update-ref", "refs/pull/2/head", "HEAD")
        self.pulls["2"] = {**self.pulls["1"], "number": 2, "headRefOid": self.git("rev-parse", "HEAD")}
        self.git("checkout", "-q", "master")
        self.open(3, self.entry("- [gamma](https://[evil) - Prints modules."))
        self.open(4, self.entry(self.GAMMA))
        with patch.object(review_prs, "page_facts", side_effect=RuntimeError("odd page")):
            records = self.review()
        self.assertEqual([record["merge"] for record in records.values()], ["clean", "unknown", "clean", "clean"])
        self.assertIn("Read it by hand", records["2"]["next"]["action"])
        self.assertEqual([item["name"] for item in records["3"]["items"]], ["README text"])
        self.assertEqual(records["4"]["items"][0]["checks"]["usability"]["status"], UNKNOWN)

    def test_changes_that_a_plain_diff_hides(self):
        workflow = ".github/workflows/é check.yml"
        self.commit({workflow: "on: push\n", "tool.sh": "x\n"})
        self.root = self.git("rev-parse", "HEAD")
        for name, change in (
                ("binary", lambda: (self.origin / "a.bin").write_bytes(b"\0\1\2")),
                ("rename", lambda: self.git("mv", workflow, ".github/workflows/other.yml")),
                ("mode", lambda: (self.origin / "tool.sh").chmod(0o755)),
                ("workflow", lambda: (self.origin / workflow).write_text("on: pull_request_target\npermissions: write-all\n"))):
            with self.subTest(name=name):
                self.git("checkout", "-q", "-B", "work", self.root)
                change()
                self.git("add", ".")
                self.git("commit", "-q", "-m", name)
                self.git("update-ref", "refs/pull/1/head", "HEAD")
                head = self.git("rev-parse", "HEAD")
                self.git("checkout", "-q", "master")
                self.open(2, self.entry(self.BETA))
                self.pulls = {"1": {**self.pulls["2"], "number": 1, "headRefOid": head}}
                item, = self.review()["1"]["items"]
                self.assertEqual(item["change"], "files")
                if name == "workflow":
                    self.assertEqual(item["checks"]["privileges"]["status"], CONCERN)


class EvidenceTests(Backlog):
    def inspect(self, url, facts=None, error=None, text="Prints modules.", section="Tools", listed=()):
        store = review_prs.Store(self.data)
        entry, = parse(f"## {section}\n- [beta]({url}) - {text}")

        def read(*arguments):
            if error:
                raise error
            return {slug: facts for slug in arguments[0]} if review_prs.github_slug(url) else facts
        with patch.object(review_prs, "read_projects" if review_prs.github_slug(url) else "page_facts", read):
            return review_prs.Inspector(store, listed)(entry)

    def test_repository_states(self):
        for change, status, text in (({}, VERIFIED, "Not archived"), ({"archived": True}, CONCERN, "archived"),
                                     ({"name": "example/new"}, CONCERN, "moved to example/new")):
            with self.subTest(change=change):
                result = self.inspect(f"https://github.com/example/beta{len(text)}",
                                      {**REPOSITORY, "name": f"example/beta{len(text)}", **change})["maintenance"]
                self.assertEqual(result["status"], status)
                self.assertIn(text, result["reason"])

    def test_what_a_readme_says_about_the_project_itself(self):
        for number, (text, status) in enumerate((
                ("> [!IMPORTANT]\n> This repository is no longer maintained.", CONCERN), ("# DEPRECATED\n", CONCERN),
                ("> beta is no longer being actively developed.", CONCERN),
                ("This Terraform provider has been deprecated in favor of another one.", CONCERN),
                ("driftctl is great, but it is no longer maintained.", VERIFIED),  # about another project
                ("- Warn about deprecated syntax, unused declarations.", VERIFIED),
                ("The old flags are not supported.", VERIFIED))):
            with self.subTest(text=text):
                name = f"example/said{number}"
                result = self.inspect(f"https://github.com/{name}", {**REPOSITORY, "name": name, "readme": text})
                self.assertEqual(result["maintenance"]["status"], status)

    def test_license_fork_and_services(self):
        result = self.inspect("https://github.com/example/copy", {
            **REPOSITORY, "name": "example/copy", "license": None, "fork": "example/alpha", "readme": "Asks OpenAI."})
        self.assertIn("No license was detected", result["safety"]["reason"])
        self.assertIn("names OpenAI", result["safety"]["reason"])
        self.assertEqual((result["value"]["status"], result["value"]["facts"]), (CONCERN, {"fork": "example/alpha"}))

    def test_where_a_hosted_tool_sends_data(self):
        for number, (body, section, expected) in enumerate((
                ("Runs in your browser. Pricing", "Tools", "Check that it holds"), ("Privacy Policy", "Tools", "has a privacy"),
                ("Paste your plan.", "Tools", "does not say"), ("Paste your plan.", "Learning and Studying", None))):
            url = f"https://site.example/data{number}"
            with patch.object(review_prs, "fetch_page", return_value=(200, url, body)):
                facts = Backlog.original_page_facts(url)
            with self.subTest(body=body, section=section):
                result = self.inspect(url, facts, section=section)
                self.assertEqual("safety" in result, expected is not None)
                self.assertIn(expected or "", result.get("safety", {}).get("reason", ""))
                self.assertEqual("mentions prices" in result["disclosure"]["reason"], "Pricing" in body)

    def test_missing_and_unreadable_are_different(self):
        for number, (facts, error, status) in enumerate((
                ({"state": "gone", "status": 404}, None, CONCERN), (None, review_prs.Unavailable("429"), UNKNOWN))):
            for url in (f"https://github.com/example/{number}", f"https://site.example/{number}"):
                with self.subTest(url=url):
                    self.assertEqual({check["status"] for check in self.inspect(url, facts, error).values()}, {status})

    def test_redirect_to_another_site(self):
        self.assertIn("redirects to other.example", self.inspect(
            "https://site.example/x", {**PAGE, "final": "https://other.example/"})["maintenance"]["reason"])

    def test_directory_is_judged_by_its_own_document(self):
        for number, (found, status) in enumerate(((None, UNKNOWN), ({"state": "ok", "url": "https://github.com/x", "readme":
                                                   "## Install\n```\nterraform init\n```"}, VERIFIED))):
            with self.subTest(status=status), patch.object(
                    review_prs, "path_facts", return_value=found or {"state": "missing"}):
                result = self.inspect(f"https://github.com/example/beta/tree/main/terraform{number}", REPOSITORY)
                self.assertEqual(result["usability"]["status"], status)
        with patch.object(review_prs, "path_facts", side_effect=AssertionError("must not be read")):
            self.inspect("https://github.com/example/beta/tree/main/../../secrets", REPOSITORY)

    def test_claims_the_project_contradicts(self):
        long = "Manages things.\n" * 200
        provider = {"resources": ["server", "size"], "readme": "terraform terraform"}
        checklist = {"readme": "Terraform. It checks 23 of the 36 lines in Terraform files."}
        listed = parse("## Tools\n- [driftless](https://github.com/example/driftless) - Finds drift.")
        for number, (facts, text, section, name, words) in enumerate((
                (provider, "Servers, SSH keys and firewalls.", "Community providers", "accuracy", "firewalls, SSH keys"),
                (checklist, "Reports which of 36 checks a repository meets.", "Tools", "accuracy", "23 of 36"),
                ({}, "Successor to the archived driftless.", "Tools", "accuracy", "is not archived"),
                ({"readme": long + "terraform"}, "Runs Terraform stacks.", "Tools", "purpose", "only once"),
                ({"readme": long}, "Runs Terraform stacks.", "Tools", "purpose", "never mentions"))):
            with self.subTest(text=text, words=words):
                result = self.inspect(f"https://github.com/example/claim{number}", {
                    **REPOSITORY, "name": f"example/claim{number}", **facts}, text=text, section=section, listed=listed)[name]
                self.assertEqual(result["status"], CONCERN)
                self.assertIn(words, result["reason"])

    def test_claims_that_hold_are_not_questioned(self):
        for number, (facts, text, section) in enumerate((
                ({"resources": ["firewall", "ssh_key"]}, "Servers, SSH keys and firewalls.", "Community providers"),
                ({"resources": ["address"]}, "Provider for [Example firewalls](https://x.example).", "Community providers"),
                ({"readme": "terraform terraform. It checks 23 of the 36 lines."}, "Answers 23 of 36 checks.", "Tools"))):
            with self.subTest(text=text):
                result = self.inspect(f"https://github.com/example/true{number}", {
                    **REPOSITORY, "name": f"example/true{number}", **facts}, text=text, section=section)
                self.assertNotEqual(result.get("accuracy", {}).get("status"), CONCERN)

    def test_what_a_website_shows_about_itself(self):
        guide = {"url": "https://docs.site.example/terraform", "mentions": 40}
        for number, (facts, section, usability, maintenance) in enumerate((
                ({}, "Tools", UNKNOWN, UNKNOWN),
                ({"documentation": guide, "dated": "2026-01-02"}, "Tools", VERIFIED, VERIFIED),
                ({"documentation": {**guide, "mentions": 1}}, "Tools", UNKNOWN, UNKNOWN),
                ({"mentions": 30}, "Tools", UNKNOWN, UNKNOWN),
                ({"mentions": 30}, "Learning and Studying", VERIFIED, UNKNOWN),
                ({"repositories": ["someone/unrelated"]}, "Tools", UNKNOWN, UNKNOWN))):
            with self.subTest(facts=facts, section=section):
                result = self.inspect(f"https://site.example/{number}", {**PAGE, **facts}, section=section)
                self.assertEqual((result["usability"]["status"], result["maintenance"]["status"]), (usability, maintenance))

    def test_page_facts_stay_on_the_site(self):
        body = ('<a href="/docs/terraform">Terraform</a><a href="https://evil.example/docs/terraform">Terraform</a>'
                '<a href="http://site.example/docs/x">Docs</a><time datetime="2026-01-02T00:00">x</time>'
                '<time datetime="9999-01-01">x</time><a href="https://github.com/example/beta.git">code</a>')
        with patch.object(review_prs, "fetch_page", side_effect=lambda url: (200, url, body)) as fetch:
            facts = Backlog.original_page_facts("https://site.example/")
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         ["https://site.example/", "https://site.example/docs/terraform"])
        self.assertEqual((facts["dated"], facts["repositories"]), ("2026-01-02", ["example/beta"]))

    def test_evidence_in_an_older_shape_is_read_again(self):
        store = review_prs.Store(self.data)
        store.evidence("page:x", lambda: {"state": "ok"})
        with patch.object(review_prs, "EVIDENCE", review_prs.EVIDENCE + 1):
            self.assertIsNone(review_prs.Store(self.data).cached("page:x"))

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
        self.assertRaises(review_prs.Unavailable, review_prs.PublicOnly().redirect_request,
                          urllib.request.Request("https://site.example"), None, 302, "", {}, "http://site.example/")

    def test_private_addresses_are_not_read(self):
        for address in ("127.0.0.1", "169.254.169.254", "10.0.0.8", "[::1]"):
            with self.subTest(address=address):
                self.assertRaisesRegex(review_prs.Unavailable, "not public", review_prs.fetch_page, f"https://{address}/")
                self.assertRaisesRegex(review_prs.Unavailable, "not public", review_prs.PublicOnly().redirect_request,
                                       urllib.request.Request("https://site.example"), None, 302, "", {}, f"https://{address}/")

    def test_page_text_is_read_in_linear_time(self):
        self.assertEqual(review_prs.visible("a<!-- x --><script>b()</script><p title='y'>c</p><style>d"), "a c ")
        self.assertEqual(review_prs.title_of("<TITLE>\n A  b </title>"), "A b")
        start = time.monotonic()
        for part in ("<!--", "<title", "<a ", '<a href="', "<time ", "<script", "#", "1 of ", 'href="x '):
            page = "<a " * (part[0] == "h") + part * (400_000 // len(part))
            with patch.object(review_prs, "fetch_page", return_value=(200, "https://site.example", page)):
                Backlog.original_page_facts("https://site.example")
            review_prs.Inspector.guidance(page, [])
        self.assertLess(time.monotonic() - start, 10)

    def test_slow_server_is_given_up(self):
        with patch.object(review_prs, "read_page", lambda _: time.sleep(5)):
            start = time.monotonic()
            self.assertRaisesRegex(review_prs.Unavailable, "too long", review_prs.fetch_page, "https://site.example", 0.1)
        self.assertLess(time.monotonic() - start, 2)

    def test_registry_outage_is_not_absence(self):
        answers = {"registry.terraform.io": (200, "", '{"version": "1.0.0"}'), "api.opentofu.org": (503, "", "")}
        with patch.object(review_prs, "fetch_page", lambda url: answers[url.split("/")[2]]):
            self.assertRaises(review_prs.Unavailable, review_prs.registry_facts, "example", "beta")

    def test_numbers_of_any_length(self):
        long = {**REPOSITORY, "name": "example/long", "readme": "It checks " + "9" * 5000 + " of 36 lines."}
        self.inspect("https://github.com/example/long", long, text="Answers 36 checks.")

    def test_outage_keeps_older_evidence(self):
        store = review_prs.Store(self.data)
        store.evidence("page:x", lambda: {"state": "ok", "n": 1})
        later = review_prs.now() + timedelta(days=8)

        def fail():
            raise review_prs.Unavailable("down")
        with patch.object(review_prs, "now", return_value=later):
            self.assertEqual(review_prs.Store(self.data).evidence("page:x", fail)["value"], {"state": "ok", "n": 1})
            self.assertEqual(review_prs.Store(self.data).evidence("page:x", lambda: {"state": "ok", "n": 2})["value"]["n"], 2)
        with patch.object(review_prs, "now", return_value=later + timedelta(days=40)):
            for _ in range(2):  # an outage this long says something about the project
                self.assertEqual(review_prs.Store(self.data, refresh=True).evidence("page:x", fail)["value"]["state"], "lost")


Backlog.original_page_facts = staticmethod(review_prs.page_facts)


class WorkflowTests(unittest.TestCase):
    @staticmethod
    def pull(*suites):
        """Build the part of GitHub's answer that describes the checks of one commit."""
        nodes = []
        for change in suites:
            run = {"event": "pull_request", "url": "", "createdAt": "2026-01-01T00:00:00Z",
                   "updatedAt": "2026-01-31T00:00:05Z", "workflow": {"name": "checks"}}
            suite = {"status": "COMPLETED", "conclusion": "SUCCESS", "jobs": 1} | change
            nodes.append({"status": suite["status"], "conclusion": suite["conclusion"], "checkRuns": {"totalCount": suite["jobs"]},
                          "workflowRun": {name: change.get(name, value) for name, value in run.items()}})
        return {"commits": {"nodes": [{"commit": {"checkSuites": {"nodes": nodes}}}]}}

    def test_runs_that_never_started(self):
        for change, expected in (({"conclusion": "FAILURE", "jobs": 0}, "expired"),
                                 ({"conclusion": "FAILURE", "jobs": 0, "updatedAt": "2026-01-08T00:00:00Z"}, "cancelled"),
                                 ({"conclusion": "FAILURE", "jobs": 2}, "failure"),
                                 ({"conclusion": "ACTION_REQUIRED", "jobs": 0}, "approval"),
                                 ({"conclusion": None, "status": "QUEUED", "jobs": 0}, "queued")):
            with self.subTest(expected=expected):
                state = review_prs.workflows(self.pull(change))["checks"]
                self.assertEqual(state["state"], expected)
                self.assertEqual(state.get("deadline"), "2026-01-31T00:00:00+00:00" if expected == "approval" else None)

    def test_cancelled_duplicate_does_not_hide_a_green_run(self):
        suites = [{"conclusion": "CANCELLED", "createdAt": "2026-01-01T00:00:09Z"}, {}]
        for order in (suites, suites[::-1]):
            self.assertEqual(review_prs.workflows(self.pull(*order))["checks"]["state"], "success")

    def test_only_pull_request_runs_count(self):
        self.assertEqual(review_prs.workflows(self.pull({"event": "push", "conclusion": "FAILURE"})), {})
        self.assertEqual(review_prs.workflows({}), {})

    def test_approval_of_an_older_commit_is_not_current(self):
        pull = {"headRefOid": "new", "author": {"login": "someone"}, "reviews": {"nodes": [
            {"author": {"login": "someone"}, "state": "APPROVED", "submittedAt": "2026-01-02", "commit": {"oid": "new"}},
            {"author": {"login": "maintainer"}, "authorAssociation": "MEMBER", "state": "APPROVED", "submittedAt": "2026-01-01", "commit": {"oid": "old"}}]}}
        review = review_prs.human_review(pull)
        self.assertEqual((review["by"], review["current"]), ("maintainer", False))

    def test_only_maintainers_review_and_ask(self):
        passer = {"author": {"login": "passer", "__typename": "User"}, "authorAssociation": "NONE"}
        pull = {"headRefOid": "new", "author": {"login": "someone"}, "comments": {"nodes": [{**passer, "createdAt": "2026-01-02"}]},
                "reviews": {"nodes": [{**passer, "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-01", "commit": None}]}}
        self.assertEqual((review_prs.human_review(pull)["state"], review_prs.activity(pull)["asked"]), ("none", None))

    def test_mixed_states_are_not_green(self):
        for state in ("timed_out", "startup_failure", "waiting", "pending", "requested", "stale", "something_new"):
            with self.subTest(state=state):
                states = {"a": {"state": "success"}, "b": {"state": state}}
                self.assertEqual(review_prs.hosted(states)["state"], state)
        self.assertEqual(review_prs.hosted({"a": {"state": "success"}, "b": {"state": "skipped"}})["state"], "success")


class GitHubTests(unittest.TestCase):
    """What is asked of GitHub, and when to stop asking."""

    def answers(self, *replies):
        """Let gh give these (status, headers, body) replies in turn."""
        replies = iter(replies)
        self.asked, self.slept = [], []

        def run(command, **_):
            self.asked.append(command[3:])
            status, headers, body = next(replies)
            head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
            text = f"HTTP/2.0 {status} x\r\n{head}\r\n{body if isinstance(body, str) else json.dumps(body)}" if status else ""
            return subprocess.CompletedProcess(command, status != 200, text, "")
        for target, name, value in ((review_prs.subprocess, "run", run), (review_prs.time, "sleep", self.slept.append)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_quota_stops_the_run_instead_of_looking_like_an_answer(self):
        used = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1767225600"}
        for reply in ((403, used, "API rate limit exceeded"), (429, {"Retry-After": "900"}, "secondary rate limit"),
                      (200, used, {"errors": [{"type": "RATE_LIMIT"}]}), (200, used, {"errors": [{"type": "RATE_LIMITED"}]})):
            with self.subTest(status=reply[0]):
                self.answers(reply)
                with self.assertRaises(review_prs.QuotaUsed):
                    review_prs.graphql("query{x}")
                self.assertEqual((len(self.asked), self.slept), (1, []))

    def test_submitted_text_cannot_fake_a_used_quota(self):
        self.answers((200, {}, {"errors": [{"message": "You have exceeded a secondary rate limit."}]}))
        self.assertRaises(review_prs.QuotaUsed, review_prs.graphql, "query{x}")
        self.answers((200, {}, {"data": {"rateLimit": {"cost": 1}, "body": "RATE_LIMITED rate limit"}}))
        self.assertEqual(review_prs.graphql("query{x}")["body"], "RATE_LIMITED rate limit")

    def test_short_pause_is_waited_for(self):
        self.answers((403, {"Retry-After": "300"}, "secondary rate limit"), (200, {}, {"a": 1}))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual((review_prs.api("x"), self.slept), ({"a": 1}, [300]))
            self.answers(*[(403, {"Retry-After": "300"}, "secondary rate limit")] * 9)
            self.assertRaisesRegex(review_prs.QuotaUsed, r"after \w+ \d+, \d+:\d\d [AP]M New York time", review_prs.api, "x")
        self.assertEqual(self.slept, [300, 300])

    def test_retries_are_bounded_and_missing_is_not_retried(self):
        self.answers(*[(502, {}, "")] * 9)
        self.assertRaises(review_prs.Unavailable, review_prs.api, "x")
        self.assertEqual(len(self.asked), 4)
        self.answers((None, {}, ""), (404, {}, "{}"))
        self.assertIsNone(review_prs.api("x"))
        self.answers((403, {"X-RateLimit-Remaining": "9"}, "Forbidden"))
        self.assertRaises(review_prs.Unavailable, review_prs.api, "x")
        self.assertEqual(len(self.asked), 1)

    def project(self, commit="a" * 40, **changes):
        empty = {f"readme{index}": None for index in range(len(review_prs.READMES))}
        return {"nameWithOwner": "example/beta", "isFork": False, "parent": None, "isArchived": False, "stargazerCount": 1, "pushedAt": "2026-01-01T00:00:00Z",
                "licenseInfo": {"spdxId": "MIT"}, "defaultBranchRef": {"target": {"oid": commit}}, "releases": {"nodes": []},
                **empty, "readme1": {"text": "# Beta"}, **changes}

    def projects(self, **found):
        errors = [{"type": "NOT_FOUND"}] if None in found.values() else []
        return 200, {}, {"data": {"rateLimit": {"cost": 1}, **found}, "errors": errors}

    def test_projects_are_read_together_and_files_once_for_each_commit(self):
        tree = {"tree": [{"path": "docs/resources/box.md"}, {"path": "box_test.go"}]}
        with tempfile.TemporaryDirectory() as directory:
            store = review_prs.Store(directory)
            self.answers(self.projects(project0=self.project(), project1=None), (200, {}, tree),
                         self.projects(project0=self.project()), self.projects(project0=self.project("b" * 40)), (200, {}, tree))
            found = review_prs.read_projects(["example/beta", "example/gone"], store)
            self.assertEqual((found["example/beta"]["resources"], found["example/beta"]["tests"]), (["box"], 1))
            self.assertEqual((found["example/beta"]["readme"], found["example/gone"]), ("# Beta", {"state": "gone"}))
            later = review_prs.Store(directory, refresh=True)
            with patch.object(review_prs, "now", return_value=review_prs.now() + timedelta(days=99)):
                review_prs.read_projects(["example/beta"], later)
                self.assertEqual(len(self.asked), 3)  # the same commit, so no second listing
                review_prs.read_projects(["example/beta"], later)
            self.assertEqual(self.asked[-1], [f"repos/example/beta/git/trees/{'b' * 40}?recursive=1"])

    def test_empty_repository_and_unusual_readme(self):
        self.answers(self.projects(project0=self.project(defaultBranchRef=None, readme1=None)),
                     self.projects(project0=self.project(readme1=None)),
                     (200, {}, {"path": "README.adoc", "content": "QmV0YQ=="}), (200, {}, {"tree": []}))
        with tempfile.TemporaryDirectory() as directory:
            empty, other = (review_prs.read_projects(["example/beta"], review_prs.Store(directory))["example/beta"] for _ in "ab")
        self.assertEqual((empty["readme"], empty["files"], other["readme"]), ("", 0, "Beta"))


class DecisionTests(Backlog):
    BETA = "- [beta](https://github.com/example/beta) - Prints which modules a change affects."
    GAMMA = "- [gamma](https://site.example/tool) - Draws a plan as a tree."

    def decided(self, *lines, **fields):
        """Open #1 with the given entries, review it, accept it, and check that the decision stands."""
        self.open(1, self.entry("\n".join(lines or [self.BETA])))
        self.runs["1"] = GREEN
        self.review(refresh=True)
        self.decide(1, **fields)
        record = self.review()["1"]
        self.assertEqual((record["reconsider"], record["blockers"]), ([], ["ready"]))
        self.assertEqual(record["items"][0]["checks"]["purpose"]["status"], VERIFIED)

    def assert_stands(self, **options):
        record = self.review(**options)["1"]
        self.assertEqual((record["reconsider"], record["blockers"]), ([], ["ready"]))

    def assert_flagged(self, *reasons, **options):
        """The decision is kept, but it is not shown as something to carry out."""
        record = self.review(**options)["1"]
        self.assertEqual(record["reconsider"], list(reasons))
        self.assertEqual((record["outcome"], record["blockers"][0]), ("accept", "reevaluate"))
        self.assertEqual(record["decision"]["recommendation"], "Include it.")
        return record

    def test_description_changes_without_a_push(self):
        self.decided()
        self.pulls["1"]["body"] = "I maintain it.\r\n\r\n"
        self.assert_stands()  # only the spacing differs
        self.pulls["1"]["body"] = "I maintain it. It needs a paid plan now."
        self.assert_flagged("the title or description changed",
                            "new evidence about disclosure of beta (prompts: none → monetization)")

    def test_evidence_changes_while_every_status_stays_the_same(self):
        for change, text in (({"license": "BUSL-1.1"}, "safety of beta (license: MIT → BUSL-1.1)"),
                             ({"releases": [{"tag": "v2.0.0", "date": "2026-02-02", "assets": 0}]},
                              "maintenance of beta (release line: 1 → 2)")):
            with self.subTest(change=change):
                self.repository = {**REPOSITORY, "releases": [{"tag": "v1.4.0", "date": "2026-01-01", "assets": 0}]}
                self.decided()
                before = json.loads((self.data / "records.json").read_text())["1"]["items"][0]["inspected"]
                self.repository.update(change)
                record = self.assert_flagged(f"new evidence about {text}", refresh=True)
                self.assertEqual({name: check["status"] for name, check in before.items()},
                                 {name: check["status"] for name, check in record["items"][0]["inspected"].items()})

    def test_quiet_changes_do_not_reopen_a_decision(self):
        self.repository["releases"] = [{"tag": "v1.4.0", "date": "2026-01-01", "assets": 0}]
        self.decided()
        self.repository.update(stars=900, pushed="2026-05-05T00:00:00Z", commit="e" * 40, tests=7,
                               releases=[{"tag": "v1.5.0", "date": "2026-05-05", "assets": 2}])
        self.assert_stands(refresh=True)
        self.commit({"README.md": README.replace("Explains Terraform state", "Explains how state works"), "other.md": "x"})
        self.assert_stands()
        with patch.object(review_prs, "read_projects", side_effect=review_prs.Unavailable("down")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assert_stands(refresh=True)

    def test_update_branch_keeps_the_decision(self):
        self.decided()
        self.commit({"other.md": "x"})
        self.git("checkout", "-q", "work")
        self.git("merge", "-q", "--no-edit", "master")
        self.pulls["1"]["headRefOid"] = head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/pull/1/head", head)
        self.git("checkout", "-q", "master")
        self.assert_stands()

    def test_recorded_answer_does_not_hide_new_evidence(self):
        answer = {"status": "verified", "reason": "Active."}
        self.decided(checks={**DECISION["checks"], "maintenance": answer})
        self.repository["archived"] = True
        checks = self.assert_flagged("new evidence about maintenance of beta (archived: no → yes)", refresh=True)["items"][0]["checks"]
        self.assertEqual((checks["maintenance"]["status"], checks["maintenance"]["earlier"]["reason"]), (CONCERN, "Active."))
        self.assertEqual(checks["purpose"]["status"], VERIFIED)
        self.assertIn("Answered before this changed: verified, Active.", (self.data / "report/pr/1.md").read_text())

    def test_compared_submission_changes_merges_or_closes(self):
        for change, text in (("edit", "changed"), ("merge", "is on the list now"), ("close", "was closed")):
            with self.subTest(change=change):
                self.git("reset", "-q", "--hard", self.root)
                self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
                self.decided(compared=[2])
                if change == "edit":
                    self.open(2, self.entry(self.GAMMA.replace("Draws", "Prints"), "## Learning\n\n"))
                else:
                    del self.pulls["2"]
                if change == "merge":
                    self.commit(self.entry(self.GAMMA, "## Learning\n\n"))
                self.assert_flagged(f"#2, which it was compared with, {text}")

    def test_similar_project_appears(self):
        rival = "- [delta](https://github.com/example/delta) - Prints which modules a change affects, as a table."
        self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
        self.decided()
        self.open(2, self.entry(rival, "## Learning\n\n"))
        self.assert_flagged("#2, which adds the similar project delta, changed")
        self.open(2, self.entry(self.GAMMA, "## Learning\n\n"))
        self.assert_stands()
        self.open(3, self.entry(rival, "## Learning\n\n"))
        self.assert_flagged("a similar project, delta, was submitted in #3")
        del self.pulls["3"]
        self.assert_stands()
        self.commit({"README.md": README.replace("Terraform files.\n", f"Terraform files.\n{rival}\n")})
        self.assert_flagged("a similar project, delta, was added to the list")

    def test_similar_project_that_was_already_there(self):
        rival = "- [delta](https://github.com/example/delta) - Prints which modules a change affects, as a table."
        self.open(2, self.entry(rival, "## Learning\n\n"))
        self.decided()  # the report showed it, so it does not reopen the decision
        del self.pulls["2"]
        self.commit({"README.md": README.replace("Terraform files.\n", f"Terraform files.\n{rival}\n")})
        self.assert_flagged("a similar project, delta, was added to the list")

    def test_text_outside_the_entry_is_part_of_the_decision(self):
        self.decided()
        self.open(1, {"README.md": self.entry(self.BETA)["README.md"].replace("# List", "# List\n\nBuy [this](https://x.example).")})
        self.assert_flagged("README text was added to it")

    def test_facts_that_appear_or_vanish(self):
        link = "https://github.com/example/terraform-provider-beta"
        registry = {"state": "ok", "terraform": "1.0.0", "opentofu": "1.0.0"}
        self.repository["name"] = "example/terraform-provider-beta"
        with patch.object(review_prs, "registry_facts", side_effect=lambda *_: dict(registry)):
            self.decided(f"- [beta]({link}) - Prints which modules a change affects.")
            registry.update(terraform=None, opentofu=None)
            record = self.review(refresh=True)["1"]
        self.assertIn("registries: terraform, opentofu → none", " ".join(record["reconsider"]))

    def test_prices_that_appear_later(self):
        page = {**PAGE, "data": "silent", "prices": False}
        with patch.object(review_prs, "page_facts", side_effect=lambda _: dict(page)):
            self.decided("- [beta](https://beta.example) - Prints which modules a change affects.")
            page["prices"] = True
            record = self.assert_flagged("new evidence about disclosure of beta (prices: no → yes)", refresh=True)
        self.assertIn("mentions prices", record["items"][0]["checks"]["disclosure"]["reason"])

    def test_formatting_and_neighbors_on_master(self):
        self.decided()
        self.commit({"README.md": README.replace("- [alpha](https://github.com/example/alpha) - Formats",
                                                 "* [alpha](https://github.com/example/alpha)  -  Formats")})
        self.assertEqual(self.review()["1"]["reconsider"], [])

    def test_action_update_next_to_another_one(self):
        name, lines = ".github/workflows/x.yml", [f"- uses: a/{letter}@{'1' * 40} # v1" for letter in "abcdefgh"]
        self.commit({name: "\n".join(lines)})
        self.root = self.git("rev-parse", "HEAD")
        self.open(1, {name: "\n".join([lines[0].replace("1" * 40, "2" * 40), *lines[1:]])}, "")
        self.runs["1"] = GREEN
        self.review()
        self.decide(1)
        self.assert_stands()
        self.commit({name: "\n".join([*lines[:-1], lines[-1].replace("1" * 40, "3" * 40)])})
        self.assert_stands()

    def test_link_outage_is_not_a_dead_link(self):
        self.decided()
        for why, expected in (("Rejected status code: 503 Service Unavailable", []),
                              ("Network error: could not connect (https://site.example/issue/404)", []),
                              ("Rejected status code: 404 Not Found", ["new evidence about placement of beta (broken link: no → yes)"])):
            with self.subTest(why=why), patch.object(
                    check_new_links, "check_urls", lambda urls, _, why=why: ([f"{url}: {why}" for url in urls], [])):
                self.assertEqual(self.review(refresh=True)["1"]["reconsider"], expected)

    def test_link_that_breaks_the_report_is_checked_alone(self):
        self.open(1, self.entry(self.BETA))
        self.open(2, self.entry("- [gamma](https://site.example/tool.) - Draws a plan as a tree."))

        def check(urls, _):
            if any(url.endswith(".") for url in urls):
                raise ValueError("Lychee report is incomplete")
            return [], []
        with patch.object(check_new_links, "check_urls", check):
            records = self.review()
        self.assertEqual([record["links"]["status"] for record in records.values()], ["passed", "review"])

    def test_two_links_into_one_page(self):
        lines = [f"- [{name}](https://site.example/tool#{name}) - {text}" for name, text in (
            ("beta", "Prints which modules a change affects."), ("gamma", "Draws a plan as a tree."))]
        entries = {name: {"outcome": "accept", "checks": DECISION["checks"]} for name in ("beta", "gamma")}
        self.decided(*lines, entries=entries)
        self.assertIn("same name", review_decisions.invalid(DECISION, self.twins()))

    def twins(self):
        self.open(1, self.entry("- [beta](https://a.example) - Prints modules.\n- [beta](https://b.example) - Draws plans."))
        return self.review()["1"]

    def test_draft_and_objection_are_not_ready(self):
        self.decided()
        review = {"author": {"login": "other", "__typename": "User"}, "authorAssociation": "COLLABORATOR",
                  "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-01T00:00:00Z", "commit": {"oid": self.pulls["1"]["headRefOid"]}}
        approval = {**review, "author": {"login": "third", "__typename": "User"}, "state": "APPROVED"}
        for nodes, expected in (([review], ["independent"]), ([{**review, "commit": {"oid": "older"}}], ["independent"]),
                                ([review, approval], ["independent"]), ([review, {**review, "state": "APPROVED"}], ["ready"])):
            self.pulls["1"]["reviews"] = {"nodes": nodes}
            self.assertEqual(self.review()["1"]["blockers"], expected)
        self.pulls["1"].update(reviews={"nodes": []}, isDraft=True)
        self.assertIn("draft", self.review()["1"]["blockers"])

    def test_listed_alternative_changes(self):
        alternative = {"name": "alpha", "url": "https://github.com/example/alpha", "difference": "Formats files."}
        self.decided(alternatives=[alternative])
        self.commit({"README.md": README.replace("Formats Terraform files.", "Formats files. :skull:")})
        self.assert_flagged("the listed entry for github.com/example/alpha changed")
        self.commit({"README.md": README.replace("- [alpha](https://github.com/example/alpha) - Formats Terraform files.\n", "")})
        self.assert_flagged("the listed entry for github.com/example/alpha was removed")

    def test_one_of_two_entries_changes(self):
        entries = {name: {"outcome": "accept", "checks": {
            **DECISION["checks"], "value": {"status": "verified", "reason": f"{name} is useful."}}} for name in ("beta", "gamma")}
        self.decided(self.BETA, self.GAMMA, entries=entries)
        self.open(1, self.entry("\n".join([self.BETA, self.GAMMA.replace("Draws", "Prints")])))
        beta, gamma = self.assert_flagged("the proposed text or files for gamma changed")["items"]
        self.assertEqual((beta["checks"]["value"]["status"], gamma["checks"]["value"]["status"]), (VERIFIED, UNKNOWN))
        self.assertEqual(gamma["checks"]["value"]["earlier"]["reason"], "gamma is useful.")

    def test_changed_instructions_and_vanished_proof(self):
        self.decided()
        self.repository["readme"] = "# Beta\n\nTerraform helper. Contact sales for access.\n"
        self.assert_flagged("new evidence about usability of beta (an example: yes → no; install steps: yes → no)", refresh=True)
        self.repository = {"state": "gone"}
        record = self.assert_flagged("new evidence about maintenance of beta (found: yes → no)",
                                     "new evidence about usability of beta (found: yes → no)", refresh=True)
        self.assertEqual(record["items"][0]["checks"]["usability"]["status"], CONCERN)

    def test_vanished_document_inside_a_repository(self):
        link = "https://github.com/example/beta/tree/main/tool"
        guide = {"state": "ok", "url": link, "readme": "## Install\n```\nterraform init\n```"}
        with patch.object(review_prs, "path_facts", return_value=guide) as read:
            self.decided(f"- [beta]({link}) - Prints which modules a change affects.")
            read.return_value = {"state": "missing"}
            self.assert_flagged("new evidence about usability of beta (document: yes → no)", refresh=True)

    def test_reply_between_the_report_and_the_decision(self):
        self.open(1, self.entry(self.BETA))
        self.runs["1"] = GREEN
        self.review()
        said = (review_prs.now() + timedelta(minutes=1)).isoformat()
        self.pulls["1"]["comments"] = {"nodes": [{"author": {"login": "someone", "__typename": "User"}, "createdAt": said}]}
        self.decide(1)
        with patch.object(review_prs, "now", return_value=review_prs.now() + timedelta(minutes=9)):
            self.assert_flagged("the author replied")

    def test_author_replies_or_reopens(self):
        self.decided()
        later = "2999-01-01T00:00:00Z"
        maintainer = {"author": {"login": "maintainer", "__typename": "User"}, "authorAssociation": "OWNER", "createdAt": later}
        self.pulls["1"]["comments"] = {"nodes": [maintainer]}
        self.assert_stands()
        self.pulls["1"]["comments"] = {"nodes": [{**maintainer, "author": {"login": "someone", "__typename": "User"}}]}
        self.assert_flagged("the author replied")
        self.pulls["1"]["comments"] = {"nodes": []}
        self.pulls["1"]["timelineItems"] = {"nodes": [{"createdAt": later}]}
        self.assert_flagged("it was reopened")

    def test_time_sensitive_decision(self):
        self.decided(revisit="2999-01-01")
        with patch.object(review_prs, "now", return_value=review_prs.when("2999-01-02T00:00:00Z")), \
                patch.object(review_prs, "FRESH", timedelta(days=10 ** 6)):
            self.assert_flagged("its revisit date, 2999-01-01, has come")

    def test_confirming_keeps_the_history(self):
        self.decided()
        self.repository["license"] = "BUSL-1.1"
        self.review(refresh=True)
        self.command("1", "--confirm", "Still fine.")
        self.assert_stands()
        decision = json.loads((self.data / "decisions.json").read_text())["1"]
        self.assertEqual([old["recommendation"] for old in decision["history"]], ["Include it."])

    def command(self, *arguments):
        """Run the command line against the local repository. Return what it said when it refused."""
        said = io.StringIO()
        with patch("sys.argv", ["review_prs.py", *arguments, "--data", str(self.data), "--repository", "example/list"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(said), \
                patch.object(review_prs.Mirror, "__init__", self.local_mirror(review_prs.Mirror.__init__)):
            try:
                review_prs.main()
            except SystemExit:
                return said.getvalue()
        return ""

    def test_rejected_decision_changes_nothing(self):
        self.decided()
        path = self.data / "decisions.json"
        before = path.read_text()
        full = ["1", "--decide", "accept", "--action", "Merge.", *(
            part for name in ("purpose", "value", "usability") for part in ("--answer", f"{name}=x")), *(
            part for field in ("recommendation", "for", "against") for part in ("--set", f"{field}=x"))]
        self.assertIn("missing against", self.command(*full[:-2]))
        self.assertIn("compared with 9", self.command(*full, "--compared", "9"))
        self.assertIn("review it first", self.command("7", *full[1:]))
        self.assertEqual(path.read_text(), before)
        self.assertEqual(self.command(*full), "")
        self.assertEqual(json.loads(path.read_text())["1"]["recommendation"], "x")

    def test_answers_belong_to_one_project(self):
        self.open(1, self.entry(f"{self.BETA}\n{self.GAMMA}"))
        self.runs["1"] = GREEN
        self.review()
        said = [part for field in ("recommendation", "for", "against") for part in ("--set", f"{field}=x")]
        both = [part for name in ("beta", "gamma") for part in ("--entry", f"{name}=accept")]
        shared = [part for name in ("purpose", "value", "usability") for part in ("--answer", f"{name}=beta lists modules")]
        own = [part for project in ("beta", "gamma") for name in ("purpose", "value", "usability")
               for part in ("--answer", f"{project}:{name}={project} does this")]
        start = ["1", "--decide", "accept", "--action", "Merge.", *said, *both]
        self.assertIn("beta is accepted, but nobody has answered", self.command(*start, *shared))
        self.assertEqual(self.command(*start, *own), "")
        self.assertEqual(self.command("1", "--confirm", "Yes.", "--entry", "beta=accept"), "")
        record = self.review()["1"]
        self.assertEqual(record["blockers"], ["ready"])
        self.assertEqual([item["checks"]["value"]["reason"] for item in record["items"]], ["beta does this", "gamma does this"])

    def test_unusable_decision_does_not_stop_the_run(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        self.decide(1, against="")
        with contextlib.redirect_stderr(io.StringIO()):
            record = self.review()["1"]
        self.assertEqual((record["outcome"], record["gaps"]), (None, ["The recorded decision is not used: missing against."]))

    def local_mirror(self, original):
        def start(mirror, *arguments):
            original(mirror, *arguments)
            mirror.remote = str(self.origin)
        return start

    def test_older_decisions_are_converted_and_kept(self):
        self.open(1, self.entry(self.BETA))
        self.runs["1"] = GREEN
        self.review()
        old = {"queue": "candidate", "action": "Merge.", "for": "Fills a gap.", "concerns": ["It is new."],
               "checks": DECISION["checks"], "reviewed": {"head": "x", "metadata": "x", "checklist": "1",
                                                          "statuses": "x", "rivals": {}, "date": "2026-01-01"}}
        (self.data / "decisions.json").write_text(json.dumps({"1": old}))
        record = self.review()["1"]
        self.assertEqual((record["outcome"], record["blockers"]), ("accept", ["reevaluate"]))
        self.assertEqual(record["decision"]["against"], "It is new.")
        self.assertEqual(record["items"][0]["checks"]["purpose"]["earlier"]["status"], VERIFIED)
        self.assertEqual(json.loads((self.data / "decisions.v1.json").read_text()), {"1": old})

    def test_decisions_stay_out_of_public_reports(self):
        self.decided()
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            record = self.review()["1"]
        self.assertIsNone(record["decision"])
        for path in (self.data / "report").rglob("*.*"):
            self.assertNotIn("Fills a gap", path.read_text(), path.name)

    def test_what_blocks_each_outcome(self):
        self.open(1, self.entry(self.BETA))
        self.review()
        for fields, hosted, expected in (
                ({}, "success", ["ready"]), ({}, "failure", ["ci"]), ({}, "approval", ["approval"]),
                ({"hold": "x"}, "success", ["held"]), ({"outcome": "edits"}, "success", ["edits"]),
                ({"outcome": "changes", "draft": "x"}, "approval", ["author", "approval"]),
                ({"outcome": "maintainer", "question": "x"}, "success", ["judgment"]),
                ({"independent": "A maintainer wrote it."}, "success", ["independent"]),
                ({"outcome": "decline", "change": "x"}, "failure", ["close"]),
                ({"outcome": "defer", "change": "x"}, "success", ["held"])):
            with self.subTest(fields=fields, hosted=hosted):
                self.runs["1"] = {"check": {**GREEN["check"], "state": hosted}}
                self.decide(1, **fields)
                self.assertEqual(self.review()["1"]["blockers"], expected)

    def test_closing_for_inactivity_waits_for_the_author(self):
        self.open(1, self.entry(self.BETA))
        asked = {"author": {"login": "maintainer", "__typename": "User"}, "authorAssociation": "MEMBER",
                 "createdAt": "2026-01-01T00:00:00Z"}
        self.pulls["1"]["comments"] = {"nodes": [asked]}
        self.review()
        self.decide(1, outcome="changes", draft="Please say what it does.")
        for day, expected in (("2026-01-01", "2027-02-23"), ("2027-03-01", "2027-04-30")):
            with self.subTest(day=day):
                asked["createdAt"] = f"{day}T00:00:00Z"
                self.assertEqual(str(review_decisions.inactive_from(self.review()["1"])), expected)
        self.pulls["1"]["comments"]["nodes"].append(
            {"author": {"login": "someone", "__typename": "User"}, "createdAt": "2027-03-02T00:00:00Z"})
        self.assertIsNone(review_decisions.inactive_from(self.review()["1"]))

    def test_each_outcome_needs_its_explanation(self):
        for change, lacking in (({"outcome": "maybe"}, "outcome"), ({"action": ""}, "action"), ({"against": ""}, "against"),
                                ({"outcome": "changes"}, "draft"), ({"outcome": "decline"}, "change"),
                                ({"outcome": "maintainer"}, "question"), ({"outcome": "defer"}, "change")):
            with self.subTest(change=change):
                self.assertIn(lacking, review_decisions.invalid({**DECISION, **change}))
        self.assertIsNone(review_decisions.invalid(DECISION))

    def test_acceptance_needs_the_central_questions_answered(self):
        self.open(1, self.entry(self.BETA))
        record = self.review()["1"]
        self.assertIsNone(review_decisions.invalid(DECISION, record))
        some = {"purpose": DECISION["checks"]["purpose"]}
        self.assertIn("nobody has answered: value", review_decisions.invalid({**DECISION, "checks": some}, record))
        record["items"][0]["inspected"]["value"]["status"] = CONCERN  # a doubt of the script is not an answer
        self.assertIn("nobody has answered: value", review_decisions.invalid({**DECISION, "checks": some}, record))
        self.assertIsNone(review_decisions.invalid({**DECISION, "checks": some, "outcome": "decline", "change": "x"}, record))

    def test_every_entry_needs_its_own_outcome(self):
        self.open(1, self.entry(f"{self.BETA}\n{self.GAMMA}"))
        record = self.review()["1"]
        for entries, problem in (({}, "beta, gamma"), ({"beta": {"outcome": "accept"}}, "gamma"),
                                 ({"beta": {"outcome": "accept"}, "gamma": {"outcome": "decline"}}, "gamma cannot be merged")):
            with self.subTest(entries=entries):
                self.assertIn(problem, review_decisions.invalid({**DECISION, "entries": entries}, record))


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
        self.assertEqual([line.replace("\\|", "").count("|") for line in rows if "details" in line], [9])

    def test_every_pull_request_is_listed_once(self):
        for number in (1, 2, 3):
            self.open(number, self.entry(f"- [n{number}](https://github.com/example/n{number}) - Prints which modules changed."))
        self.review()
        self.decide(2)
        records = self.review()
        placed = [record["number"] for found in review_report.arranged(records).values() for record in found]
        self.assertEqual(sorted(placed), [1, 2, 3])
        states = [state for states in review_report.QUEUES.values() for state in states]
        self.assertEqual(sorted(states), sorted(review_decisions.READINESS))  # nothing can fall between the queues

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
