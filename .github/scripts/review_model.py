"""The review record shared by the CI summary and the maintainer commands.

Automation may verify facts. It never answers a question of judgment: those checks stay
"unknown" until a reviewer records an answer, so a quiet run cannot look like an approval.
"""

from collections import Counter
from functools import lru_cache
import hashlib
import html
import json
import math
import re

SCHEMA = 2  # shape of the record
CHECKLIST = "2"  # meaning of the checks; bump it to have recorded decisions looked at again

VERIFIED, CONCERN, UNKNOWN, NOT_APPLICABLE = "verified", "concern", "unknown", "n/a"

# Where the support for a status comes from, weakest first. Documentation says what a project claims
# to do; "inspected" means the source, a release or a registry was read; "test run" that it was tried.
CLAIM, DOCUMENTED, INSPECTED, TESTED = "author claim", "documented", "inspected", "test run"

ENTRY_CHECKS = {
    "purpose": "Who uses it, for which Terraform or OpenTofu task, with what input and result?",
    "value": "What does it add over the closest entries on master and in other open PRs?",
    "usability": "Is there an install or access path and an example, demo or sample output?",
    "accuracy": "Do the claims match the actual capabilities and limits?",
    "maintenance": "Is this the canonical, maintained home of the project?",
    "safety": "What does it run, read or send, and under which license?",
    "disclosure": "Are affiliation, cost and access terms clear?",
    "placement": "Are the section, links and wording right?",
}
FILE_CHECKS = {
    "scope": "Is the change limited to what the PR describes?",
    "pinning": "Are actions pinned to full commit hashes that match the named version?",
    "privileges": "Are triggers, permissions and safeguards unchanged or justified?",
    "compatibility": "Do the release notes and a hosted run support the change?",
}

# The checks answer four questions. An entry cannot be accepted while one of ANSWERED is open.
QUESTIONS = {
    "Why would a Terraform user care?": ("purpose",),
    "What does it add to the list?": ("value",),
    "Does it work?": ("usability", "accuracy"),
    "Can people trust it?": ("maintenance", "safety", "disclosure"),
    "Is the entry right?": ("placement",),
}
ANSWERED = ("purpose", "value", "usability")

# What to look for in each kind of project. One project can be several kinds.
LENSES = {
    "Provider": "Which resources it manages, and for whom. Providers for different services can each belong here, so "
                "compare them for users of the same service. Look for a registry page, an example, import, and how "
                "secrets are kept in state.",
    "Module": "Infrastructure that others can reuse, not a wrapper around one resource. Look for inputs, outputs, a "
              "complete example and the provider versions it supports.",
    "Learning resource": "Terraform content of its own, current versions, and which part is free.",
    "Hosted or commercial service": "A way to try the Terraform part, public documentation of it, clear prices, and what happens to "
                      "state, plans and credentials.",
    "Editor extension": "A marketplace page, which files it reads, and what it adds to the official extension.",
    "CI/CD": "The permissions and secrets it needs, how it treats forks, and whether it applies exactly what was reviewed.",
    "Testing": "What it runs against, which mistakes it finds, and where it differs from the real cloud.",
    "Security and policy": "Its rules, what it reports or blocks, and what it cannot see, such as unknown values in a plan.",
    "Visualization": "Whether it reads code, a plan or state, whether it resolves references or matches names, and where "
                     "the file goes.",
    "Cost": "Where prices come from and how old they are, what is left out, and how unknown usage is treated.",
    "AI-assisted": "A Terraform workflow that someone can repeat, what is sent to which service, and how the result is "
                   "checked before it is applied. Prompting a general model is not enough.",
    "Developer tool": "An install that works, what it reads and changes, and what it does that Terraform or a listed "
                      "tool does not.",
}
ASSISTED = re.compile(r"\bAI\b|\bLLMs?\b|\bMCP\b|\bGPT\b|\bClaude\b|\bCopilot\b|\bartificial intelligence\b|\bagentic\b")

STOP = frozenset(
    "terraform opentofu tofu provider providers the and for with that from into your you are can its this "
    "not without over using use used uses via based tool tools other them their then each when which "
    "across any all has have how more one two also open source free support supports".split())


# Entries describe the same job in different words. These patterns find submissions to compare
# and group them in reports. They say nothing about quality.
TASKS = {
    "Exam practice": r"\bexams?\b|\bcertifi|\bpractice (?:questions|test)",
    "Courses and simulators": r"\bcourse|\blessons?\b|\bsimulat|\bplayground|\bexercises?\b|\blearn(?:ing)?\b|\btutorial",
    "Local cloud emulation": r"\bemulat|\bcompatible cloud|\blocalstack",
    "Drift detection": r"\bdrift",
    "Import existing resources": r"\bimport(?:s|ing)?\b(?!ant)|\bexisting (?:\w+ ){0,3}(?:resources|infrastructure)|"
                                 r"\breverse terraform|\bcodif|\bunmanaged",
    "Cost estimation": r"\bcosts?\b|\bfinops|\bpric(?:e|es|ing)\b|\bsurcharge|\bsavings\b|\begress",
    "Diagrams and graphs": r"\bdiagram|\bgraphs?\b|\bvisuali[sz]|\bdraws?\b",
    "Terminal interfaces": r"\b(?:tui|terminal (?:user interface|ui)|textual user interface|user interface for terraform)\b",
    "Plan review": r"\bplans?\b.{0,80}\b(?:review|summar|risk|destroy|view|prett|ease|worksheet|gate|comment|changes)|"
                   r"\b(?:review|summar\w*|risk|view\w*|visuali[sz]e|check\w*)\b.{0,60}\bplans?\b",
    "Static checks and security": r"\blint|\bstatic analy|\bscan|\baudit|\bsecurity|\bmisconfig|\bvalidat|\brules\b",
    "Code generation": r"\bcdk\b|\bsynth|\bprogramming languages?|\bgenerat\w+ (?:\w+ ){0,3}(?:terraform|hcl)|\bengine\b",
    "Version upgrades": r"\bversion constraints?|\bupgrad|\bup to date\b",
    "Apply automation": r"\bpull requests?\b|\borchestrat|\bcollaborat|\bapprov|\bplan(?:s)?(?:,| and) appl|\bterraform cloud\b",
    "Registries": r"\bregistr|\bpackages?\b.{0,40}\bmodules?|\bpackage hoster|\bcaching\b",
    "Uptime and on-call": r"\buptime|\bon-call|\bstatus pages?|\bmonitors\b",
    "Azure networks and platforms": r"\bazure\b.{0,60}\b(?:network|firewall|modules|landing|integration)|\bhub.and.spoke",
    "Secrets and certificates": r"\bsecrets?\b|\bvault\b|\bcertificates?\b",
    "Kapitan": r"\bkapitan",
    "Cloud hosting": r"\b(?:servers?|vms?|gpu|load balancers|volumes)\b",
}
TASKS = {name: re.compile(pattern, re.I) for name, pattern in TASKS.items()}


def tasks(text):
    """Return the tasks an entry's description mentions."""
    prose = re.sub(r"\]\([^)]*\)|https?://\S+", " ", text)
    return [name for name, pattern in TASKS.items() if pattern.search(prose)]


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def check(status, reason, basis="", evidence=(), facts=None):
    """Answer one check. facts are the things that would change the answer if they changed.

    Leave out what moves by itself, such as dates, stars and counts, and anything that could not be read.
    """
    return {"status": status, "reason": reason, "basis": basis, "evidence": list(evidence),
            **({"facts": facts} if facts else {})}


def source(url, checked, note=""):
    return {"url": url, "checked": checked, "note": note}


def words(text):
    """Reduce text to comparable words; links contribute their label but not their address."""
    text = re.sub(r"\]\([^)]*\)|https?://\S+|:\w+:", " ", text)
    found = re.findall(r"[a-z][a-z0-9]{2,}", text.lower())
    return [re.sub(r"(?<=\w{4})(?:ies|ing|ers?|ed|e?s)$", "", word) for word in found if word not in STOP]


class Corpus:
    """Rank entries by shared distinctive words. A shortlist to compare, not a verdict."""

    def __init__(self, items):
        self.items = list(items)  # dicts with name, text, section, url and where
        self.counts = [self.count(item["text"], item["section"]) for item in self.items]
        seen = Counter(word for count in self.counts for word in count)
        self.weight = {word: math.log(1 + len(self.items) / n) for word, n in seen.items()}
        self.norms = [self.norm(count) for count in self.counts]

    @staticmethod
    @lru_cache(maxsize=None)  # the list is compared again for every pull request
    def count(text, section):
        """Weigh a shared task or section more than a shared word. Small sections say the most."""
        return Counter(words(text)) + Counter({name: 3 for name in [*tasks(text), f"in {section}"]})

    def norm(self, count):
        return math.sqrt(sum((n * self.weight.get(word, 0)) ** 2 for word, n in count.items()))

    def closest(self, entry, skip, limit=5, floor=0.12):
        """Return the items most similar to an entry for which skip(item) is false."""
        query = self.count(entry.text, entry.section)
        size = self.norm(query)
        ranked = []
        for item, count, norm in zip(self.items, self.counts, self.norms):
            shared = query.keys() & count.keys()
            if not shared or skip(item):
                continue
            score = sum(query[word] * count[word] * self.weight[word] ** 2 for word in shared) / (size * norm)
            if score >= floor:
                top = sorted(shared, key=lambda word: (-self.weight[word], word))[:4]
                ranked.append({**item, "score": round(score, 2), "shared": top})
        return sorted(ranked, key=lambda item: (-item["score"], item["name"]))[:limit]


def kind_of(section, name, url):
    if "provider" in section.lower() or name.lower().startswith("terraform-provider-"):
        return "provider"
    if re.search(r"modules|boilerplates", section, re.I):
        return "module"
    if re.search(r"learning|books|apps|tutorial|guides|how-to|videos|miscellaneous|configuration|"
                 r"^(?:azure|aws|google cloud)$|writing custom", section, re.I):
        return "learning"
    if re.search(r"platforms|registries", section, re.I):
        return "platform"
    return "tool"


def lenses(section, name, url, text):
    """Name the kinds of project an entry is, so that a reviewer knows what to look for."""
    kind = kind_of(section, name, url)
    if kind in ("provider", "module", "learning"):
        return [{"provider": "Provider", "module": "Module", "learning": "Learning resource"}[kind]]
    found = tasks(text)
    prose = re.sub(r"\]\([^)]*\)|https?://\S+", " ", text)
    kinds = {
        "Hosted or commercial service": kind == "platform" and "self-hosted" not in section.lower()
        or not re.search(r"//(?:www\.)?(?:github\.com|marketplace\.visualstudio\.com)/", url),
        "Editor extension": bool(re.search(r"editor|vs code", section, re.I)),
        "CI/CD": section == "CI" or bool(re.search(r"\bGitHub Actions?\b|\bpull requests?\b", prose, re.I)),
        "Testing": section == "Testing", "Security and policy": "Static checks and security" in found,
        "Visualization": "Diagrams and graphs" in found, "Cost": "Cost estimation" in found,
        "AI-assisted": bool(ASSISTED.search(prose))}
    return [name for name, applies in kinds.items() if applies] or ["Developer tool"]


def problems(record):
    """Explain why a record is malformed; an empty list means it is usable."""
    found = []
    if record.get("schema") != SCHEMA:
        found.append(f"schema {record.get('schema')!r} is not {SCHEMA}")
    for item in record.get("items", []):
        expected = FILE_CHECKS if item["change"] == "files" else ENTRY_CHECKS
        if set(item["checks"]) != set(expected):
            found.append(f"{item['name']}: checks do not match the checklist")
        for name, result in item["checks"].items():
            if result["status"] not in (VERIFIED, CONCERN, UNKNOWN, NOT_APPLICABLE):
                found.append(f"{item['name']}: {name} has status {result['status']!r}")
            if not result["reason"]:
                found.append(f"{item['name']}: {name} gives no reason")
    if not record.get("items") and not record.get("gaps"):
        found.append("nothing was reviewed and no gap explains why")
    if not record.get("next"):
        found.append("no next action")
    return found


def code_span(text, fallback):
    """Return an inert code span, or the fallback when the text could break out of one."""
    if text and len(text) <= 80 and text.isprintable() and not re.search(r"[`<>%|\\]", text):
        return f"`{text}`"
    return fallback


def escape_markdown(text):
    """Make submitted prose render as plain text in Markdown, including tables."""
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202e\u2066-\u2069]+", " ", str(text))
    text = html.escape(text, quote=False)
    text = re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", text)
    # Break autolinks and mentions, which Markdown would otherwise create on its own.
    text = re.sub(r"(?i)\b(https?|ftp)://", r"\1&#58;//", text)
    return re.sub(r"(?i)\bwww\.", "www&#46;", text).replace("@", "&#64;")
