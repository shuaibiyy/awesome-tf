#!/usr/bin/env python3
"""Assess a pull request against the review checklist. Findings never fail the check."""

import argparse
from collections import Counter
import json
import os
import re
import subprocess
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

from review_model import (
    CHECKLIST, CLAIM, CONCERN, FILE_CHECKS, INSPECTED, NOT_APPLICABLE, SCHEMA, TESTED, UNKNOWN, VERIFIED, Corpus,
    LENSES, check, code_span, digest, kind_of, lenses)

MARKER = ":heavy_dollar_sign:"
ENTRY = re.compile(
    r"\s*[-*+]\s+\[(?P<name>(?:\\.|[^\[\]\\]|\[[^\[\]]*\])+)\]"
    r"\((?P<url>https?://(?:[^()\s]|\([^()\s]*\))+)[^()]*\)")
URL = re.compile(r"https?://(?:[^()\s<>\"]|\([^()\s]*\))+")
TRACKING = re.compile(
    r"utm_\w+|gclid|fbclid|msclkid|mc_[ce]id|ref|ref_src|referrer|src|source|via|"
    r"aff|affiliate(?:_id)?|partner|campaign", re.I)

SHORTENERS = {"bit.ly", "t.co", "goo.gl", "tinyurl.com", "ow.ly", "lnkd.in", "amzn.to", "buff.ly", "rebrand.ly", "cutt.ly"}
MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}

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
    r"\bpaid\b|\bpricing (?:page|plans?|tiers?)\b|\bsubscriptions?\b|\bpurchase\b|\bfreemium\b|\bcommercial\b|"
    r"\bfree (?:plan|tier|trial)\b|\benterprise (?:edition|plan|tier)\b|(?<![\w`{])\$\d[\d.,]*", re.I)
NOT_PAID = re.compile(
    r"\b(?:no|not|non|never|nothing|without|isn['’]t)\b[^.;\n]{0,40}?"
    r"\b(?:paid|pricing|subscriptions?|purchase|commercial|sold|compensated)\b", re.I)
# A free project may mention something separate that is paid.
OPTIONAL = re.compile(r"\boptional (?:\w+ )?(?:paid|pro|premium)\b[^.;\n]*", re.I)

PROMOTIONAL = re.compile(
    r"\b(?:best|leading|powerful|blazing\w*|revolutionary|seamless(?:ly)?|cutting-edge|next-gen\w*|"
    r"ultimate|effortless(?:ly)?|world-class|enterprise-grade|agentic)\b|\b100%", re.I)
COMPARATIVE = re.compile(
    r"\b(?:successor|replacement for|alternative to|better than|faster than|unlike|archived|abandoned)\b", re.I)
ACTION = re.compile(r"\]\([^)]*\)\s*[-–—]\s*(?:an? )?GitHub Action\b", re.I)
USES = re.compile(r"^\+\s*(?:-\s*)?uses:\s*(\S+)", re.M)
PRIVILEGED = re.compile(r"^\+.*(?:pull_request_target|workflow_run|secrets\.|:\s*write\b|write-all)", re.M)
LONGEST = 4000  # characters in an entry; the patterns below are not meant for more
MARKER_OR_LINK = re.compile(r":\w+:|[\[\]()]")
SAFEGUARD = re.compile(r"^(?:\.github/|lychee\.toml$|\.typos\.toml$)")

# What a reviewer should do about each prompt. Fixed text, so it is safe to render anywhere.
ADVICE = {
    "affiliation": "Ask the author to state their affiliation, or that they have none.",
    "bundle": "Decide on each project separately. Ask for a split if they need different answers.",
    "changed-description": "Check the new wording against the project. The link check cannot.",
    "changed-link": "Confirm the new link is the same project.",
    "comparative": "Check the claim about another project, or ask for neutral wording.",
    "duplicate": "Keep one entry, or ask why both are useful.",
    "maintainer": "Someone who does not maintain this list with the author has to decide.",
    "monetization": "Find out what is paid, then decide whether the paid marker fits.",
    "promotional": "Suggest a neutral, factual description.",
    "same-name": "Confirm the entries are different projects.",
    "section": "Consider the section that matches this kind of project.",
    "site-name": "Name the page the link opens, not the whole site.",
    "thin": "Ask what the reader can do with it.",
    "tracking-url": "Ask for the canonical URL.",
    "unmentioned": "Ask why it is part of this pull request, and check that it is not listed already.",
}

# The check each prompt belongs to, so that a new prompt reopens the right answer.
RULES = {
    "purpose": {"thin"}, "value": {"duplicate", "unmentioned"}, "accuracy": {"changed-description", "promotional", "comparative"},
    "maintenance": {"changed-link"}, "disclosure": {"affiliation", "maintainer", "monetization"}, "safety": set(),
    "placement": {"tracking-url", "same-name", "section", "site-name"}, "usability": set(),
}


class Entry(NamedTuple):
    line: int
    name: str
    url: str
    text: str
    section: str = ""


class Change(NamedTuple):
    kind: str  # added, edited, relinked, moved or removed
    entry: Entry
    old: Entry | None = None


class Finding(NamedTuple):
    rule: str
    line: int
    message: str


def readable(url):
    try:
        return bool(urlsplit(url).netloc)
    except ValueError:  # such as https://[oops
        return False


def parse(markdown):
    """Return the entries. Lines that are too long or have an unusable link are left to review_text."""
    entries, section = [], ""
    for number, text in enumerate(markdown.splitlines(), 1):
        if len(text) > LONGEST:
            continue
        if heading := re.match(r"#{2,6}\s+(.+)", text):
            section = COMMENT.sub("", heading[1]).replace(MARKER, "").strip()
        elif (match := ENTRY.match(text)) and readable(match["url"]):
            entries.append(Entry(number, match["name"], match["url"], text.strip(), section))
    return entries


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


def named_after_site(entry):
    """Tell whether an entry has the name of a website but links to one page deep inside it."""
    host, path, _ = identity(entry.url)
    name = re.sub(r"[^a-z0-9]", "", entry.name.lower())
    return path.count("/") >= 2 and host != "github.com" and name in host.replace("-", "").split(".")[:-1]


def compare(base, head):
    """Pair up the entries of two README versions and describe what changed."""
    left = list(base)

    def take(match):
        old = next((old for old in left if match(old)), None)
        if old:
            left.remove(old)
        return old

    remaining = [entry for entry in head
                 if not take(lambda old: (old.text, old.section) == (entry.text, entry.section))]
    changes = []
    for entry in remaining:
        if old := take(lambda old: old.text == entry.text):
            changes.append(Change("moved", entry, old))
    moved = {change.entry.line for change in changes}
    for entry in remaining:
        if entry.line in moved:
            continue
        key = identity(entry.url)
        if old := take(lambda old: identity(old.url) == key):
            changes.append(Change("edited", entry, old))
        elif old := take(lambda old: old.name == entry.name):
            changes.append(Change("relinked", entry, old))
        else:
            changes.append(Change("added", entry))
    changes += [Change("removed", old) for old in left]
    return changes


def review_entries(base_markdown, head_markdown):
    """Return the new entries and the findings for entries a change adds or edits."""
    base, head = parse(base_markdown), parse(head_markdown)
    changes = [change for change in compare(base, head) if change.kind not in {"moved", "removed"}]
    keys = {entry.line: identity(entry.url) for entry in head}
    touched_lines = {change.entry.line for change in changes}
    known_urls = set(URL.findall(base_markdown))
    findings = []
    for kind, entry, old in changes:
        if kind == "edited":
            findings.append(Finding("changed-description", entry.line,
                                    f"The text of \"{entry.name}\" changed but its link did not, so "
                                    "link checks cannot confirm the new wording."))
        else:
            if kind == "relinked":
                findings.append(Finding("changed-link", entry.line,
                                        f"\"{entry.name}\" now links to {entry.url} instead of {old.url}. "
                                        "Confirm it is the same project."))
            for other in head:
                # When a change adds both sides of a pair, report it once, on the second.
                if other.line == entry.line or (other.line in touched_lines and other.line > entry.line):
                    continue
                if keys[other.line] == keys[entry.line]:
                    findings.append(Finding("duplicate", entry.line,
                                            f"\"{entry.name}\" has the same link as line {other.line}."))
                elif kind == "added" and other.name.casefold() == entry.name.casefold():
                    findings.append(Finding("same-name", entry.line,
                                            f"\"{entry.name}\" has the same name as line {other.line}. "
                                            "Confirm they are different projects."))
        for url in URL.findall(entry.text):
            if url not in known_urls and (names := tracking_parameters(url)):
                findings.append(Finding("tracking-url", entry.line,
                                        f"{url} has a possible tracking parameter ({', '.join(names)}). "
                                        "Prefer the canonical URL."))
            elif url not in known_urls and urlsplit(url).netloc.lower().removeprefix("www.") in SHORTENERS:
                findings.append(Finding("tracking-url", entry.line, f"{url} hides where it leads. Prefer the canonical URL."))
    return [change.entry for change in changes if change.kind == "added"], findings


def review_wording(changes, sections):
    """Point at wording and placement the contribution guide asks reviewers to look at."""
    findings = []
    for kind, entry, old in changes:
        if kind not in {"added", "edited"}:
            continue
        prose = URL.sub("", entry.text.split("](", 1)[1])
        before = old.text if old else ""
        for rule, pattern in (("promotional", PROMOTIONAL), ("comparative", COMPARATIVE)):
            if (match := pattern.search(prose)) and match[0].lower() not in before.lower():
                findings.append(Finding(rule, entry.line, f"\"{entry.name}\" says \"{match[0]}\"."))
        if kind == "added" and len(re.findall(r"\w+", MARKER_OR_LINK.sub(" ", prose))) < 5:
            findings.append(Finding("thin", entry.line, f"\"{entry.name}\" has almost no description."))
        if kind == "added" and named_after_site(entry):
            findings.append(Finding("site-name", entry.line,
                                    f"\"{entry.name}\" is the name of the site, but the link opens one page of it."))
        if kind == "added" and entry.section == "Tools" and "CI" in sections and ACTION.search(entry.text):
            findings.append(Finding("section", entry.line,
                                    f"\"{entry.name}\" is a GitHub Action, and there is a CI section."))
        if kind == "added" and entry.name.lower().startswith("terraform-provider-") \
                and "provider" not in entry.section.lower():
            findings.append(Finding("section", entry.line,
                                    f"\"{entry.name}\" is a provider listed under \"{entry.section}\"."))
    return findings


def paid_words(added, body):
    """Return the first sign that the listed project itself costs money, or None."""
    submission = "\n".join([*(entry.text for entry in added), body]).replace(MARKER, "")
    return PAID.search(OPTIONAL.sub("", NOT_PAID.sub("", CODE.sub("", submission))))


def only_providers(added):
    return all(kind_of(entry.section, entry.name, entry.url) == "provider" for entry in added)


def cost_terms(added, body):
    """Say what the submission tells a reviewer about cost."""
    marked = any(MARKER in entry.text for entry in added)
    paid = paid_words(added, body)
    if MARKER in body and not marked:
        return "The author explains why the entry has no paid marker. Confirm that you agree."
    if paid and not marked and only_providers(added):
        return "The service behind the provider has paid parts. The marker is for projects that cost money themselves."
    if marked and not paid:
        return "The entry is marked as paid, but the submission does not say what costs money."
    if not marked and not paid and OPTIONAL.search(body):
        return "Something optional is paid. Confirm that the listed project works without it."
    return "Cost and access terms were not checked."


def review_submission(added, body, author, title="", association=""):
    """Compare new entries with what the pull request description says about them."""
    body = TEMPLATE_LABEL.sub("Affiliation", COMMENT.sub("", body))
    findings = []
    if not added:
        return findings
    if len(added) > 1:
        findings.append(Finding("bundle", added[0].line, f"The pull request adds {len(added)} projects."))
        said = f"{title}\n{body}".casefold()
        findings += [Finding("unmentioned", entry.line, f"\"{entry.name}\" is added, but the title and description do not name it.")
                     for entry in added if said.strip() and entry.name.casefold() not in said
                     and (identity(entry.url)[1].strip("/").rpartition("/")[2] or identity(entry.url)[0]).casefold() not in said]
    if association in MAINTAINERS:
        findings.append(Finding("maintainer", added[0].line, f"{author} can merge pull requests here."))
    if not STATED.search(body):
        findings.append(Finding("affiliation", added[0].line,
                                "The description does not seem to state an affiliation, or that there is none."))
    elif STATED_NONE.search(body) and any(
            identity(entry.url)[1].startswith(f"/{author.lower()}/") for entry in added):
        findings.append(Finding("affiliation", added[0].line,
                                f"The description says there is no affiliation, but {author} owns the linked repository."))
    # The description covers every entry, so mixed submissions are left to the reviewer.
    marked = {MARKER in entry.text for entry in added}
    paid = paid_words(added, body)
    if paid and marked == {False} and MARKER not in body and not only_providers(added):
        findings.append(Finding("monetization", added[0].line,
                                f"The submission mentions \"{paid[0]}\" but has no {MARKER}. "
                                "Confirm whether it needs one."))
    return findings


def entry_checks(change, rules, terms, links, inspected, conflict):
    """Answer what can be answered without judgment, and say what is missing for the rest.

    terms describes the cost, or is None when no affiliation was stated.
    """
    kind = change.kind
    if kind in {"moved", "removed"}:
        checks = dict.fromkeys(("purpose", "value", "usability", "accuracy", "maintenance", "safety", "disclosure"),
                               check(NOT_APPLICABLE, "The entry's text did not change."))
        if kind == "removed":
            checks = dict.fromkeys(checks, check(NOT_APPLICABLE, "The entry is being removed."))
            checks["maintenance"] = check(UNKNOWN, "Confirm that the project is gone or superseded.")
        checks["placement"] = check(UNKNOWN, "Confirm that the change belongs in this pull request."
                                    if kind == "removed" else "Confirm that the new section fits better.")
        return checks
    checks = {
        "purpose": check(CONCERN, "The description does not say what the reader can do with it.", INSPECTED)
        if "thin" in rules else check(UNKNOWN, "No reviewer has recorded who this helps, and how."),
        "value": check(CONCERN, "The same project may be listed already.", INSPECTED)
        if "duplicate" in rules else check(CONCERN, ADVICE["unmentioned"], INSPECTED)
        if "unmentioned" in rules else check(UNKNOWN, "No reviewer has compared it with the closest entries."),
        "usability": check(UNKNOWN, "The project was not opened in this run."),
        "maintenance": check(UNKNOWN, "The project was not opened in this run."),
        "safety": check(UNKNOWN, "The project was not opened in this run."),
    }
    checks.update({name: result for name, result in inspected.items() if checks.get(name, {}).get("status") != CONCERN})
    if wording := rules & {"changed-description", "promotional", "comparative"}:
        found = inspected.get("accuracy", {})
        known = [found["reason"]] if found.get("status") == CONCERN else []
        checks["accuracy"] = check(CONCERN, " ".join(known + [ADVICE[rule] for rule in sorted(wording)]), INSPECTED,
                                   found.get("evidence", []) if known else [])
    else:
        checks.setdefault("accuracy", check(UNKNOWN, "No reviewer has compared the claims with the project."))
    if "changed-link" in rules:
        checks["maintenance"] = check(CONCERN, ADVICE["changed-link"], INSPECTED)
    if asked := rules & RULES["disclosure"]:
        checks["disclosure"] = check(CONCERN, " ".join(ADVICE[rule] for rule in sorted(asked)), INSPECTED)
    elif kind != "added":
        checks["disclosure"] = check(NOT_APPLICABLE, "No new project is submitted.")
    elif terms:
        price = inspected.get("disclosure", {}).get("reason", "")
        checks["disclosure"] = check(UNKNOWN, f"An affiliation is stated. {price or terms}", CLAIM)
    else:
        checks["disclosure"] = check(UNKNOWN, "The affiliation could not be read.")
    if asked := rules & {"tracking-url", "same-name", "section", "site-name"}:
        checks["placement"] = check(CONCERN, " ".join(ADVICE[rule] for rule in sorted(asked)), INSPECTED)
    elif links and links["status"] == "failed":
        checks["placement"] = check(CONCERN, "A link check failed for this pull request.", TESTED)
    elif conflict:
        checks["placement"] = check(UNKNOWN, "The branch conflicts with master, so the merged result cannot be checked yet.")
    elif links and links["status"] == "passed":
        checks["placement"] = check(VERIFIED, "The link check passed. The section is still a judgment.", TESTED)
    else:
        checks["placement"] = check(UNKNOWN, "The links were not fully checked in this run.")
    return checks


def basis(rules, links, inspected):
    """Collect the facts behind each check, for comparison with the ones a decision was made on."""
    found = {name: {"prompts": sorted(rules & related), **inspected.get(name, {}).get("facts", {})}
             for name, related in RULES.items()}
    if links and links["status"] in ("passed", "review", "failed"):
        found["placement"]["broken link"] = links["status"] == "failed"
    return found


def text_item(before, after):
    """Describe README changes outside the entries, or return None when there are none."""
    def prose(markdown):
        known = {entry.line for entry in parse(markdown)}
        return Counter(line.strip() for number, line in enumerate(markdown.splitlines(), 1)
                       if line.strip() and number not in known)

    changes = compare(parse(before), parse(after))
    touched = {entry.text for change in changes for entry in (change.entry, change.old) if entry}

    def kept(markdown, common):
        """Return the lines that both versions have, in order."""
        common = Counter(common)
        lines = [line.strip() for line in markdown.splitlines()]
        return [line for line in lines if common[line] > 0 and not common.subtract([line])]
    old, new = prose(before), prose(after)
    removed, added = sorted((old - new).elements()), sorted((new - old).elements())
    both = Counter(map(str.strip, before.splitlines())) & Counter(map(str.strip, after.splitlines()))
    both = {line: count for line, count in both.items() if line and line not in touched}
    moved = [pair for pair in zip(kept(before, both), kept(after, both)) if pair[0] != pair[1]]
    spacing = before != after and not changes
    if not removed and not added and not moved and not spacing:
        return None
    text = [f"{len(added)} lines added and {len(removed)} removed outside the entries"] if added or removed else []
    text += ["The order of other lines changes"] if moved else []
    item = dict.fromkeys(FILE_CHECKS, check(NOT_APPLICABLE, "Only README text changes."))
    item["scope"] = check(UNKNOWN, "The README changes outside the submitted entries. Read the diff.")
    return {"change": "files", "name": "README text", "url": "", "line": 0, "section": "", "kind": "maintenance",
            "text": ". ".join(text) or "Only spacing changes", "closest": None,
            "digest": digest(removed, added, moved), "basis": {name: {} for name in FILE_CHECKS}, "checks": item}


def changed_files(git, before, after):
    """Read every change outside the README with git(*arguments), including modes, renames and binary files."""
    raw = git("diff", "--raw", "--no-renames", "--no-abbrev", "-z", before, after).split("\0")
    files = {name: facts.lstrip(":").split() for facts, name in zip(raw[::2], raw[1::2]) if name != "README.md"}
    if not files:
        return None
    diff = ("diff", "--no-renames", "--binary", before, after, "--")
    return {"files": files, "diff": git(*diff, ".", ":!README.md"),
            "workflows": git(*diff, ".github/workflows", ".github/actions")}


def file_item(changes):
    """Describe changes outside the README, or return None when there are none."""
    if not changes:
        return None
    files, diff, workflows = sorted(changes["files"]), changes["diff"], changes["workflows"]
    uses = USES.findall(diff)
    replaced = re.findall(r"^-\s*(?:-\s*)?uses:\s*(\S+)", diff, re.M)
    same_actions = [action.partition("@")[0] for action in uses] == [action.partition("@")[0] for action in replaced]
    loose = [action for action in uses if not action.startswith("./") and not re.search(r"@[0-9a-f]{40}$", action)]
    guarded = [name for name in files if SAFEGUARD.match(name)]
    # Line numbers move when master does, so the changed lines identify a change. Where a line sits
    # matters in a workflow, so those files count as a whole.
    routine = uses and same_actions and len(re.findall(r"^[+-](?!\+\+ |-- )", diff, re.M)) == 2 * len(uses)
    whole = [] if routine else [facts[3] for name, facts in sorted(changes["files"].items()) if name.startswith(".github/")]
    modes = [[name, facts[0], facts[1], facts[4]] for name, facts in sorted(changes["files"].items())]
    lines = re.findall(r"^(?![ @]|diff |index ).+", diff, re.M)
    if not guarded:
        privileges = check(NOT_APPLICABLE, "No workflow, script or checker configuration changes.")
    elif PRIVILEGED.search(workflows):
        privileges = check(CONCERN, "An added line mentions a privileged trigger, a secret or write access.", INSPECTED)
    elif routine and all(name.startswith(".github/workflows/") for name in guarded):
        privileges = check(VERIFIED, "Only action versions change.", INSPECTED)
    else:
        privileges = check(UNKNOWN, "This changes the repository's own checks. Read the diff.")
    return {
        "change": "files", "name": f"{len(files)} other file{'s' * (len(files) > 1)}", "url": "", "line": 0,
        "section": "", "text": ", ".join(files), "kind": "maintenance", "closest": None,
        "digest": digest(modes, whole, lines), "basis": {name: {} for name in FILE_CHECKS},
        "checks": {
            "scope": check(UNKNOWN, "Compare the diff with the description."),
            "pinning": check(NOT_APPLICABLE, "No action references change.") if not uses else
            check(CONCERN, "An action is not pinned to a full commit hash.", INSPECTED) if loose else
            check(UNKNOWN, "Every changed action uses a full commit hash. Confirm that it matches the version.", INSPECTED),
            "privileges": privileges,
            "compatibility": check(UNKNOWN, "Read the release notes and look for a green hosted run.")
            if guarded else check(NOT_APPLICABLE, "Nothing executable changes."),
        },
    }


def next_step(record, links):
    """Pick the one thing that moves the pull request forward."""
    rules = sorted({finding["rule"] for finding in record["findings"]} & ADVICE.keys())
    if record["merge"] == "conflict":
        return {"by": "author", "action": "Ask for a rebase. GitHub runs no checks on a conflicted branch."}
    if not record["items"]:
        return {"by": "maintainer", "action": "Confirm that master already has this change, then close."}
    if links and links["status"] == "failed":
        return {"by": "author", "action": "Ask for a fix for the failed link check."}
    if rules:
        return {"by": "reviewer", "action": "Check these prompts, and ask the author where they hold: "
                                            + ", ".join(rules) + "."}
    concerns = sorted({name for item in record["items"] for name, result in item["checks"].items()
                       if result["status"] == CONCERN})
    if concerns:
        return {"by": "reviewer", "action": f"Look into the concerns about {', '.join(concerns)}."}
    if all(item["change"] == "files" for item in record["items"]):
        return {"by": "reviewer", "action": "Read the diff and the hosted run."}
    return {"by": "reviewer", "action": "Open the project and record its purpose and value. Nothing here did that."}


def assess(submission, base_markdown, head_markdown, changes=None, *, conflict=False, listed=None, rivals=None,
           links=None, inspect=None):
    """Build the review record for one pull request.

    listed is master's README when the base is older, as it is for a branch with a conflict.
    rivals lists entries from other open pull requests, or is None when they were not compared.
    changes comes from changed_files. links is None when no link check ran. inspect returns checks backed by looking at the project.
    """
    base, head = parse(base_markdown), parse(head_markdown)
    compared = compare(base, head)
    added, findings = review_entries(base_markdown, head_markdown)
    findings += review_wording(compared, {entry.section for entry in head})
    body = submission.get("body") or ""
    if not submission.get("bot"):
        findings += review_submission(added, body, submission["author"], submission.get("title") or "",
                                      submission.get("association") or "")
    clean = TEMPLATE_LABEL.sub("Affiliation", COMMENT.sub("", body))
    terms = cost_terms(added, clean) if STATED.search(clean) else None
    # Submission-wide findings are attached to the first new entry but apply to all of them.
    shared = {finding.rule for finding in findings if finding.rule in RULES["disclosure"]}
    master = Corpus(dict(name=entry.name, url=entry.url, text=entry.text, section=entry.section,
                         where=f"line {entry.line}") for entry in (parse(listed) if listed else base))
    pulls = None if rivals is None else Corpus(rivals)
    items = []
    for change in compared:
        entry, old = change.entry, change.old
        rules = {finding.rule for finding in findings if finding.line == entry.line and change.kind != "removed"}
        rules |= shared if change.kind == "added" else set()
        own = {identity(entry.url)} | ({identity(old.url)} if old else set())
        inspected = inspect(entry) if inspect and change.kind not in {"moved", "removed"} else {}
        items.append({
            "change": change.kind, "name": entry.name, "url": entry.url, "line": entry.line,
            "section": entry.section, "text": entry.text,
            "was": {"text": old.text, "section": old.section, "line": old.line} if old else None,
            "kind": kind_of(entry.section, entry.name, entry.url),
            "lenses": lenses(entry.section, entry.name, entry.url, entry.text) if change.kind == "added" else [],
            "closest": None if change.kind in {"moved", "removed"} else {
                "master": master.closest(entry, lambda item: identity(item["url"]) in own),
                "pulls": pulls and pulls.closest(entry, lambda item: False),
            },
            "digest": digest(change.kind, entry.name, entry.url, entry.text, entry.section),
            "basis": basis(rules, links, inspected),
            "checks": entry_checks(change, rules, terms, links, inspected, conflict),
        })
    items += [item for item in (text_item(base_markdown, head_markdown), file_item(changes)) if item]
    record = {
        "schema": SCHEMA, "checklist": CHECKLIST,
        **{key: submission.get(key) for key in ("number", "title", "url", "author", "draft")},
        "revision": {key: submission.get(key) for key in ("base", "head", "merge")},
        "merge": "conflict" if conflict else "clean",
        "items": items, "findings": [finding._asdict() for finding in findings],
        "links": links, "gaps": [],
    }
    if conflict:
        record["gaps"].append("The branch conflicts with master, so only the proposed change was read.")
    elif not items:
        record["gaps"].append("Merging this changes nothing.")
    if rivals is None:
        record["gaps"].append("Other open pull requests were not compared.")
    if links is None:
        record["gaps"].append("No link check result was available.")
    record["next"] = next_step(record, links)
    return record


def summarize(record):
    """Render a record for the job summary, using submitted text only as inert code spans."""
    counts = Counter(finding["rule"] for finding in record["findings"])
    lines = [f"### Review checklist {record['checklist']}", "",
             "Read by a script, not a reviewer. **unknown** means nobody has checked yet.", "",
             f"**Next:** {record['next']['action']}", ""]
    if record["draft"]:
        lines += ["This pull request is a draft.", ""]
    for item in record["items"]:
        where = f" in {code_span(item['section'], 'its section')}, line {item['line']}" if item["line"] else ""
        lines += [f"#### {item['change'].capitalize()}: {code_span(item['name'], 'entry')}{where}", "",
                  "| Check | Status | Why |", "|---|---|---|"]
        lines += [f"| {name} | {result['status']} | {result['reason']} |" for name, result in item["checks"].items()]
        if item["closest"]:
            near = ", ".join(f"{code_span(other['name'], 'entry')} ({other['where']})"
                             for other in item["closest"]["master"])
            lines += ["", f"Closest on master: {near or 'no match found'}."]
        if kinds := item.get("lenses"):
            lines += ["", *(f"- {kind}: {LENSES[kind]}" for kind in kinds)]
        lines.append("")
    if counts:
        lines += ["Entry review prompts: " + ", ".join(f"{rule} {count}" for rule, count in sorted(counts.items()))
                  + ". These are prompts for a reviewer, not failures.", ""]
        lines += [f"- Line {finding['line']}, {finding['rule']}: {ADVICE[finding['rule']]}"
                  for finding in record["findings"]] + [""]
    else:
        lines += ["Entry review prompts: none. That is not a recommendation.", ""]
    lines += [f"- {gap}" for gap in record["gaps"]]
    return "\n".join(lines) + "\n\n"


def annotate(finding):
    def escape(value):
        return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice file=README.md,line={finding['line']},title=Review {finding['rule']}::"
              f"{escape(finding['message'])}")
    else:
        print(f"README.md:{finding['line']}: {finding['rule']}: {finding['message']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="commit before the change: first parent of the PR merge commit")
    parser.add_argument("head", help="commit with the change: the PR merge commit")
    parser.add_argument("event", help="GitHub pull_request event JSON")
    args = parser.parse_args()
    def git(*arguments):
        return subprocess.check_output(["git", *arguments]).decode("utf-8", "replace")
    base, head = (git("show", f"{ref}:README.md") for ref in (args.base, args.head))
    with open(args.event) as stream:
        pull_request = json.load(stream)["pull_request"]
    user = pull_request["user"]
    outcome = {"success": "passed", "failure": "failed"}.get(os.environ.get("LINK_CHECK", ""))
    record = assess({
        "number": pull_request.get("number"), "title": pull_request.get("title"),
        "url": pull_request.get("html_url"), "draft": pull_request.get("draft"),
        "body": pull_request["body"], "author": user["login"], "bot": user.get("type") == "Bot",
        "association": pull_request.get("author_association"),
        "base": args.base, "head": pull_request.get("head", {}).get("sha"), "merge": args.head,
    }, base, head, changed_files(git, args.base, args.head), links=outcome and {"status": outcome, "failures": [], "review": []})
    for finding in record["findings"]:
        annotate(finding)
    summary = summarize(record)
    print(f"{len(record['items'])} changes, {len(record['findings'])} prompts. Next: {record['next']['action']}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            stream.write(summary)


if __name__ == "__main__":
    main()
