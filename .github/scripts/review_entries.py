#!/usr/bin/env python3
"""Point reviewers at README entries that need a closer look. Findings never fail the check."""

import argparse
from collections import Counter
import json
import os
import re
import subprocess
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

MARKER = ":heavy_dollar_sign:"
ENTRY = re.compile(
    r"\s*[-*+]\s+\[(?P<name>(?:\\.|[^\[\]\\]|\[[^\[\]]*\])+)\]"
    r"\((?P<url>https?://(?:[^()\s]|\([^()\s]*\))+)[^()]*\)")
URL = re.compile(r"https?://(?:[^()\s<>\"]|\([^()\s]*\))+")
TRACKING = re.compile(
    r"utm_\w+|gclid|fbclid|msclkid|mc_[ce]id|ref|ref_src|referrer|src|source|via|"
    r"aff|affiliate(?:_id)?|partner|campaign", re.I)

TEMPLATE_LABEL = re.compile(
    r"affiliation \(maintainer, employer, paid promotion, other relationship, or none\)", re.I)
COMMENT = re.compile(r"<!--.*?-->", re.S)
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
# An answer follows the label directly. A heading or checkbox after it means it was left blank,
# and a ticked "I disclosed my affiliation" box on its own is not a disclosure.
LABEL = r"\b(?:affiliation(?: disclosure)?|disclosure)\W{0,5}?:[^\w#\[]{0,40}"
FIRST_PERSON = (
    r"\b(?:I|we)(?:['’](?:m|re|ve)| am| are| have)?(?: \w+){0,3}? "
    r"(?:maintain|maintainers?|authors?|authored|built|build|made|make|wrote|created?|creators?|"
    r"develop|developed|developers?|work|run|own|owners?|founded|(?:co-?)?founders?|sell)\b")
STATED = re.compile(
    LABEL + r"\w|" + FIRST_PERSON +
    r"|\bmy own\b|\bour own\b|\bself-submission\b|\bsubmitted (?:on behalf of|by the)\b"
    r"|\baffiliated with\b|\bno affiliation\b", re.I)
STATED_NONE = re.compile(LABEL + r"none\b", re.I)

PAID = re.compile(
    r"\bpaid\b|\bpricing\b|\bsubscriptions?\b|\bpurchase\b|\bfreemium\b|\bcommercial\b|"
    r"\bfree (?:plan|tier|trial)\b|\benterprise (?:edition|plan|tier)\b|(?<![\w`{])\$\d[\d.,]*", re.I)
NOT_PAID = re.compile(
    r"\b(?:no|not|non|never|nothing|without|isn['’]t)\b[^.;\n]{0,40}?"
    r"\b(?:paid|pricing|subscriptions?|commercial|sold|compensated)\b", re.I)


class Entry(NamedTuple):
    line: int
    name: str
    url: str
    text: str


class Finding(NamedTuple):
    rule: str
    line: int
    message: str


def parse(markdown):
    matches = ((number, text, ENTRY.match(text))
               for number, text in enumerate(markdown.splitlines(), 1))
    return [Entry(number, match["name"], match["url"], text.strip())
            for number, text, match in matches if match]


def tracking_parameters(url):
    return [name for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)
            if TRACKING.fullmatch(name)]


def identity(url):
    """Reduce equivalent spellings of a URL to one key."""
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/").removesuffix(".git")
    if host == "github.com":
        path = path.lower()
    query = urlencode(sorted((name, value) for name, value in parse_qsl(parts.query)
                             if not TRACKING.fullmatch(name)))
    return host, path, query


def review_entries(base_markdown, head_markdown):
    """Return the new entries and the findings for entries a change adds or edits."""
    base, head = parse(base_markdown), parse(head_markdown)
    unchanged = Counter(entry.text for entry in base)
    touched = []
    for entry in head:
        if unchanged[entry.text]:
            unchanged[entry.text] -= 1
        else:
            touched.append(entry)
    keys = {entry.line: identity(entry.url) for entry in head}
    touched_lines = {entry.line for entry in touched}
    # What is left in `unchanged` was removed, or is the old side of an edit.
    replaced = [entry for entry in base if unchanged[entry.text]]
    known_urls = set(URL.findall(base_markdown))
    added, findings = [], []
    for entry in touched:
        key = keys[entry.line]
        same_link = next((old for old in replaced if identity(old.url) == key), None)
        same_name = next((old for old in replaced if old.name == entry.name), None)
        old = same_link or same_name
        if old:
            replaced.remove(old)
            if same_link:
                findings.append(Finding("changed-description", entry.line,
                                        f"The text of \"{entry.name}\" changed but its link did not, so "
                                        "link checks cannot confirm the new wording."))
            else:
                findings.append(Finding("changed-link", entry.line,
                                        f"\"{entry.name}\" now links to {entry.url} instead of {old.url}. "
                                        "Confirm it is the same project."))
        else:
            added.append(entry)
            for other in head:
                # When a change adds both sides of a pair, report it once, on the second.
                if other.line == entry.line or (other.line in touched_lines and other.line > entry.line):
                    continue
                if keys[other.line] == key:
                    findings.append(Finding("duplicate", entry.line,
                                            f"\"{entry.name}\" has the same link as line {other.line}."))
                elif other.name.casefold() == entry.name.casefold():
                    findings.append(Finding("same-name", entry.line,
                                            f"\"{entry.name}\" has the same name as line {other.line}. "
                                            "Confirm they are different projects."))
        for url in URL.findall(entry.text):
            if url not in known_urls and (names := tracking_parameters(url)):
                findings.append(Finding("tracking-url", entry.line,
                                        f"{url} has a possible tracking parameter ({', '.join(names)}). "
                                        "Prefer the canonical URL."))
    return added, findings


def review_submission(added, body, author):
    """Compare new entries with what the pull request description says about them."""
    body = TEMPLATE_LABEL.sub("Affiliation", COMMENT.sub("", body))
    findings = []
    if not added:
        return findings
    if not STATED.search(body):
        findings.append(Finding("affiliation", added[0].line,
                                "The description does not seem to state an affiliation, or that there is none."))
    elif STATED_NONE.search(body) and any(
            identity(entry.url)[1].startswith(f"/{author.lower()}/") for entry in added):
        findings.append(Finding("affiliation", added[0].line,
                                f"The description says there is no affiliation, but {author} owns the linked repository."))
    # The description covers every entry, so mixed submissions are left to the reviewer.
    marked = {MARKER in entry.text for entry in added}
    submission = "\n".join([*(entry.text for entry in added), body]).replace(MARKER, "")
    paid = PAID.search(NOT_PAID.sub("", CODE.sub("", submission)))
    if paid and marked == {False}:
        findings.append(Finding("monetization", added[0].line,
                                f"The submission mentions \"{paid[0]}\" but has no {MARKER}. "
                                "Confirm whether it needs one."))
    elif not paid and marked == {True}:
        findings.append(Finding("monetization", added[0].line,
                                f"The entry has {MARKER} but the submission does not say what is paid."))
    return findings


def annotate(finding):
    def escape(value):
        return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice file=README.md,line={finding.line},title=Review {finding.rule}::{escape(finding.message)}")
    else:
        print(f"README.md:{finding.line}: {finding.rule}: {finding.message}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="commit before the change: first parent of the PR merge commit")
    parser.add_argument("head", help="commit with the change: the PR merge commit")
    parser.add_argument("event", help="GitHub pull_request event JSON")
    args = parser.parse_args()
    base, head = (subprocess.check_output(["git", "show", f"{ref}:README.md"], text=True)
                  for ref in (args.base, args.head))
    with open(args.event) as stream:
        pull_request = json.load(stream)["pull_request"]
    added, findings = review_entries(base, head)
    findings += review_submission(added, pull_request["body"] or "", pull_request["user"]["login"])
    for finding in findings:
        annotate(finding)
    counts = Counter(finding.rule for finding in findings)
    summary = "Entry review prompts: " + (
        ", ".join(f"{rule} {count}" for rule, count in sorted(counts.items())) or "none")
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            # Rule names and counts only: submitted text stays out of rendered HTML.
            stream.write(summary + ". These are prompts for a reviewer, not failures.\n\n")


if __name__ == "__main__":
    main()
