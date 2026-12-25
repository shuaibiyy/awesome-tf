#!/usr/bin/env python3
"""Review one open pull request, or all of them, and keep the evidence and decisions.

Everything here is read-only on GitHub. Submitted files, descriptions and pages are data:
they are fetched and compared, never run. Results go to a data directory outside the repository.
"""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import html
import http.client
import ipaddress
import itertools
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

import check_new_links
from review_entries import MARKER, assess, changed_files, compare, parse
from review_model import (
    CHECKLIST, CONCERN, DOCUMENTED, INSPECTED, SCHEMA, UNKNOWN, VERIFIED, check, digest, kind_of, problems,
    source, words)
import review_decisions
from review_decisions import OUTCOMES
import review_report

REPOSITORY = "shuaibiyy/awesome-tf"
BRANCH = "master"
FRESH = timedelta(days=7)
OUTDATED = timedelta(days=30)  # after this, an outage is no longer a reason to trust what was read before
MOST_ENTRIES = 20  # projects read for one pull request
FRESH_PROBLEM = timedelta(days=1)  # look again soon at anything that failed or was blocked
APPROVAL_WINDOW = timedelta(days=30)
LONGEST_PAUSE = 330  # seconds; GitHub usually asks for up to five minutes when an account is busy
FIXED = ("scan:", "tree:")  # named after their content, so what was read once never goes stale
EVIDENCE = 2  # bump when the facts kept about a project change shape, so older ones are read again

# What a description may say a provider manages, and the resource names that would back it up.
# Names of the service itself ("identity provider server") are too common to include "server".
MANAGED = {name: re.compile(pattern) for name, pattern in {
    "firewalls": r"firewall|security_group|acl", "SSH keys": r"ssh|key", "networks": r"network|vpc|subnet|vnet",
    "volumes": r"volume|disk|storage|block", "load balancers": r"balancer|lb", "DNS": r"dns|zone|record|domain",
    "databases": r"database|db|sql|postgres", "monitors": r"monitor|check", "status pages": r"page",
    "maintenance windows": r"maintenance|window", "incidents": r"incident", "certificates": r"cert",
    "backups": r"backup|snapshot", "pipelines": r"pipeline"}.items()}
# Only what a project says about itself: many descriptions mention other tools that were abandoned.
ITSELF = r"(?:this|the|our) (?:\w+ ){0,2}(?:project|repo(?:sitory)?|tool|provider|module|plugin|package|library|extension)"
OVER = r"no longer (?:\w+ ){0,2}(?:maintained|developed|supported)"
ABANDONED = re.compile(
    rf"\b{ITSELF}\b[^.\n]{{0,60}}\b(?:deprecated|archived|retired|abandoned|unmaintained|discontinued|superseded|{OVER})\b|"
    r"^\W*(?:deprecated|deprecation notice|unmaintained|end of life)\b\W|"
    r"^[^\w\n]*[\w-]+ is no longer (?:being |actively ){1,2}(?:maintained|developed)\b", re.I | re.M)
AI_SERVICE = re.compile(r"\b(?:OpenAI|Anthropic|Claude|ChatGPT|GPT-\d|Gemini|Bedrock|LLMs?)\b")
# What a page says about the files and accounts it is given: a promise, or only a policy.
PROMISE = re.compile(
    r"\b(?:in|within|inside) (?:your|the) (?:own )?browser\b|\bclient[- ]side\b|\bself-host\w*\b|"
    r"\bnever (?:leaves?|sent|uploaded|stored?|transmit\w*)\b|"
    r"\b(?:not|no|without|nothing(?: is)?) (?:is |are |ever )?(?:uploaded|stored|sent|transmitted)\b|"
    r"\b(?:don['’]t|do not|does not) (?:store|upload|send|keep)\b", re.I)
POLICY = re.compile(r"\bprivacy (?:policy|notice)\b|\bsoc ?2\b|\bdata (?:processing|protection|security)\b", re.I)
PRICES = re.compile(r"\bpricing\b|\bfree (?:plan|tier|trial)\b|[$€£]\d+(?:\.\d\d)?(?: ?/| per| one-time)", re.I)
PART_OF = re.compile(r"\b(\d{1,6}) (?:of|out of) (?:the |its |all )?(\d{1,6})\b")
MAINTAINERS = ("OWNER", "MEMBER", "COLLABORATOR")
DOCUMENTATION = re.compile(r"\b(?:docs?|documentation|guides?|reference)\b", re.I)

PULLS = """query($owner:String!,$name:String!,$after:String){rateLimit{cost} repository(owner:$owner,name:$name){
pullRequests(states:OPEN,first:50,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){
pageInfo{hasNextPage endCursor} nodes{number title body url isDraft createdAt updatedAt headRefOid authorAssociation
author{login __typename} reviews(last:20){nodes{author{login __typename} authorAssociation state submittedAt commit{oid}}}
comments(last:20){nodes{author{login __typename} authorAssociation createdAt}}
timelineItems(last:1,itemTypes:[REOPENED_EVENT]){nodes{... on ReopenedEvent{createdAt}}}
commits(last:1){nodes{commit{checkSuites(first:50){nodes{status conclusion checkRuns{totalCount}
workflowRun{event url createdAt updatedAt workflow{name}}}}}}}}}}}"""

# GitHub's own order of preference is .github, the root, then docs. Other names need a REST call.
READMES = (".github/README.md", "README.md", "readme.md", "Readme.md", "README.rst", "README", "docs/README.md")
PROJECT = """repository(owner:%s,name:%s){nameWithOwner isFork parent{nameWithOwner} isArchived stargazerCount pushedAt licenseInfo{spdxId}
defaultBranchRef{target{oid}} releases(first:5,orderBy:{field:CREATED_AT,direction:DESC}){nodes{
tagName publishedAt isDraft releaseAssets{totalCount}}} """ + " ".join(
    f'readme{index}:object(expression:"HEAD:{path}"){{... on Blob{{text}}}}' for index, path in enumerate(READMES)) + "}"
BATCH = 20  # projects in one query; each batch costs about one point


class Unavailable(Exception):
    """The answer could not be read. That says nothing about the project."""


class QuotaUsed(Exception):
    """GitHub asked for a pause that is too long to wait for. Nothing may be concluded from what is missing."""


usage = Counter()  # what this run asked of GitHub


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def when(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def request(*arguments):
    """Run one gh request and return (status, body). Wait when GitHub names a short pause, and stop for a long one."""
    for attempt in range(3):
        usage["requests"] += 1
        try:
            result = subprocess.run(["gh", "api", "--include", *arguments], capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            return None, ""
        head, _, body = result.stdout.replace("\r\n", "\n").partition("\n\n")
        status = re.match(r"HTTP/\S+ (\d+)", head)
        status = int(status[1]) if status else None
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in head.splitlines()[1:])}
        if status == 200 and arguments[0] == "graphql":
            # Only GitHub's own error counts: descriptions and READMEs in the answer could say anything.
            limited = any(error.get("type") in ("RATE_LIMIT", "RATE_LIMITED") or "rate limit" in error.get("message", "").lower()
                          for error in json.loads(body).get("errors", []))
        else:
            limited = status in (403, 429) and (headers.get("x-ratelimit-remaining") == "0" or "rate limit" in body.lower())
        if not limited:
            return status, body
        pause = int(headers.get("retry-after", 0))
        if not 0 < pause <= LONGEST_PAUSE or attempt == 2:
            reset = int(headers.get("x-ratelimit-reset", 0)) if not pause else now().timestamp() + pause
            until = f"after {review_report.local_time(datetime.fromtimestamp(reset, timezone.utc).isoformat())} " \
                "New York time" if reset else "in a few minutes"
            raise QuotaUsed(f"GitHub asked for a pause. Run this again {until}. Everything read so far is kept.")
        print(f"GitHub asked for a pause of {pause} seconds, so this run waits.", file=sys.stderr)
        time.sleep(pause)


def answered(*arguments):
    """Return the first definite answer, trying a few times when GitHub does not give one."""
    for attempt in range(4):
        status, body = request(*arguments)
        if status is not None and status < 500:
            return status, body
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise Unavailable("GitHub did not answer")


def api(path):
    """Read from the REST API. Return None for a definite 404."""
    status, body = answered(path)
    if status in (404, 451):
        return None
    if status != 200:
        raise Unavailable(f"GitHub answered {status} for {path.split('?')[0]}")
    return json.loads(body)


def graphql(query, **variables):
    """Read from the GraphQL API, which has its own quota. Something that does not exist is null."""
    fields = [part for name, value in variables.items() if value for part in ("-f", f"{name}={value}")]
    status, body = answered("graphql", "-f", f"query={query}", *fields)
    answer = json.loads(body) if status == 200 else {}
    wrong = [error for error in answer.get("errors", []) if error.get("type") != "NOT_FOUND"]
    if not answer.get("data") or wrong:
        raise Unavailable(f"GitHub could not answer a query: {wrong[0]['message'] if wrong else status}"[:200])
    usage["points"] += answer["data"]["rateLimit"]["cost"]
    return answer["data"]


class Store:
    """JSON files under one directory, with the date each piece of evidence was read."""

    def __init__(self, root, offline=False, refresh=False):
        self.root, self.offline, self.refresh = Path(root), offline, refresh
        self.reused, self.fetched = set(), set()
        (self.root / "evidence").mkdir(parents=True, exist_ok=True)

    def read(self, name, default=None):
        path = self.root / name
        return json.loads(path.read_text()) if path.exists() else default

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{threading.get_ident()}.tmp")
        temporary.write_text(json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        temporary.replace(path)

    def cached(self, key):
        """Return stored evidence that is still fresh enough to use, or None."""
        item = self.stored(key)
        if not item:
            return None
        good = item["value"].get("state") == "ok"
        fixed = good and key.startswith(FIXED)
        fresh = fixed or not self.refresh and now() - when(item["checked"]) < (FRESH if good else FRESH_PROBLEM)
        if self.offline or fresh or key in self.fetched:
            self.reused.add(key)
            return item
        return None

    def stored(self, key):
        item = self.read(f"evidence/{digest(key)}.json")
        return item if item and item.get("format") == EVIDENCE else None

    def keep(self, key, value):
        self.fetched.add(key)
        item = {"key": key, "format": EVIDENCE, "checked": now().isoformat(), "value": value}
        self.write(f"evidence/{digest(key)}.json", item)
        return item

    def evidence(self, key, fetch):
        """Return {checked, value}, fetching when it is missing or stale. Offline misses are unknown."""
        if item := self.cached(key):
            return item
        if self.offline:
            return {"checked": "", "value": {"state": "missing"}}
        try:
            value = fetch()
        except QuotaUsed:
            raise
        except Exception as error:
            # Pages and registries are untrusted, so an odd answer must not stop the other reviews.
            value = {"state": "unavailable", "why": f"{type(error).__name__}: {error}"[:200]}
            # Keep older good evidence instead of replacing it with an outage, but not forever.
            if old := self.stored(key):
                if old["value"].get("state") == "ok" and now() - when(old["checked"]) < OUTDATED:
                    return old
                if old["value"].get("state") in ("ok", "lost"):
                    value["state"] = "lost"
        return self.keep(key, value)


def read_projects(slugs, store):
    """Return the facts about each repository, many in one query. Files are listed once for each commit."""
    found = {}
    for batch in itertools.batched(slugs, BATCH):
        names = [slug.split("/") for slug in batch]
        answer = graphql("query{rateLimit{cost} " + " ".join(
            f"project{index}:{PROJECT % (json.dumps(owner), json.dumps(name))}" for index, (owner, name) in enumerate(names)) + "}")
        for index, slug in enumerate(batch):
            repo = answer[f"project{index}"]
            found[slug] = project_facts(slug, repo, store) if repo else {"state": "gone"}
    return found


def project_facts(slug, repo, store):
    commit = ((repo["defaultBranchRef"] or {}).get("target") or {}).get("oid")
    readme, path = next(((repo[f"readme{index}"]["text"], path) for index, path in enumerate(READMES)
                         if (repo[f"readme{index}"] or {}).get("text")), (None, None))
    if readme is None and commit and (other := api(f"repos/{slug}/readme")):
        readme, path = decode(other.get("content", "")), other["path"]
    files = store.evidence(f"tree:{slug}@{commit}", lambda: file_facts(slug, commit))["value"] if commit else {}
    if commit and files.get("state") != "ok":
        raise Unavailable(f"the files of {slug} could not be listed")
    return {
        "state": "ok", "name": repo["nameWithOwner"], "archived": repo["isArchived"],
        "fork": (repo["parent"] or {}).get("nameWithOwner") if repo["isFork"] else None,
        "license": (repo["licenseInfo"] or {}).get("spdxId"), "pushed": repo["pushedAt"] or "",
        "commit": commit, "stars": repo["stargazerCount"],
        "releases": [{"tag": item["tagName"], "date": item["publishedAt"], "assets": item["releaseAssets"]["totalCount"]}
                     for item in repo["releases"]["nodes"] if not item["isDraft"]],
        "readme": (readme or "")[:60000], "readme_path": path,
        **{name: files.get(name, 0) for name in ("files", "tests", "terraform_files", "examples", "workflows")},
        "resources": files.get("resources", []),
    }


def file_facts(slug, commit):
    """Count what a commit contains. A commit never changes, so this is read once."""
    if (tree := api(f"repos/{slug}/git/trees/{commit}?recursive=1")) is None:
        raise Unavailable("the files of a commit that exists were not found")
    paths = [item["path"] for item in tree.get("tree", [])]
    documented = re.compile(r"(?:^|/)docs/(?:resources|data-sources|r|d)/([\w-]+)\.(?:md|html\.markdown)$")
    return {
        "state": "ok", "files": len(paths),
        "tests": sum(bool(re.search(r"_test\.|\.tftest\.|(?:^|/)test_|\.(?:test|spec)\.|(?:^|/)tests?/", path))
                     for path in paths),
        "terraform_files": sum(path.endswith((".tf", ".tf.json", ".hcl", ".tofu")) for path in paths),
        "examples": sum(bool(re.search(r"(?:^|/)examples?/", path)) for path in paths),
        "workflows": sum(path.startswith(".github/workflows/") for path in paths),
        "resources": sorted({match[1] for path in paths if (match := documented.search(path))}),
    }


def decode(content):
    return base64.b64decode(content).decode("utf-8", "replace")


def path_facts(slug, kind, revision, path):
    """Read the document for a file or directory inside a repository."""
    place = f"readme/{path}" if kind == "tree" else f"contents/{path}"
    found = api(f"repos/{slug}/{place}?ref={revision}")
    if not found or not found.get("content"):
        return {"state": "missing"}
    return {"state": "ok", "readme": decode(found["content"])[:60000], "url": found["html_url"]}


def check_address(url):
    """Refuse anything but public https, so that a submission cannot make this machine read a private service."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise Unavailable("only https pages are read")
    try:
        found = {item[4][0] for item in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)}
    except OSError as error:
        raise Unavailable("the address could not be resolved") from error
    if not all(ipaddress.ip_address(address.partition("%")[0]).is_global for address in found):
        raise Unavailable("the address is not public")


class PublicOnly(urllib.request.HTTPRedirectHandler):
    """Submitted pages choose where they redirect, so hold redirects to the same rule."""

    def redirect_request(self, request, stream, code, message, headers, address):
        check_address(address)
        return super().redirect_request(request, stream, code, message, headers, address)


def fetch_page(url, seconds=45):
    """Read a public page as text, but not for longer than this, whatever the server does."""
    result = queue.Queue()

    def read():
        try:
            result.put((read_page(url), None))
        except Exception as error:
            result.put((None, error))
    threading.Thread(target=read, daemon=True).start()
    try:
        page, error = result.get(timeout=seconds)
    except queue.Empty:
        raise Unavailable("the page took too long") from None
    if error:
        raise error
    return page


def read_page(url, limit=2_000_000):
    check_address(url)
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; awesome-tf review; +https://github.com/shuaibiyy/awesome-tf)",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5"})
    body = b""
    try:
        with urllib.request.build_opener(PublicOnly).open(request, timeout=20) as response:
            while len(body) < limit and (part := response.read1(65536)):
                body += part
            return response.status, response.url, body[:limit].decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.url or url, ""
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise Unavailable(f"could not connect: {type(error).__name__}") from error


# Pages are untrusted and can be large, so these stop at the next "<" instead of searching the whole page.
TAG = re.compile(r"<[^<>]*>?")
ANCHOR = re.compile(r"<a\b[^<>]*>", re.I)
HREF = re.compile(r"\bhref=[\"']([^\"'#]{1,500})", re.I)
HIDDEN = re.compile(r"<!--|<(script|style|noscript)\b", re.I)


def visible(body):
    """Return the text of an HTML page without scripts and markup."""
    kept, place = [], 0
    while match := HIDDEN.search(body, place):
        kept.append(body[place:match.start()])
        end = re.compile(f"(?=</{match[1]})" if match[1] else "-->", re.I).search(body, match.end())
        place = end.end() if end else len(body)
        if not end:
            break
    kept.append(body[place:])
    return re.sub(r"\s+", " ", TAG.sub(" ", " ".join(kept)))


def title_of(body):
    start = re.search(r"<title\b[^<>]*>", body, re.I)
    return re.sub(r"\s+", " ", body[start.end():start.end() + 500].partition("<")[0]).strip()[:200] if start else ""


def mentions(text):
    return len(re.findall(r"terraform|opentofu", text, re.I))


def documentation(address, body):
    """Return the page of a site's own documentation that says the most about Terraform."""
    host = urlsplit(address).netloc
    links = {}
    for match in ANCHOR.finditer(body):
        if not (link := HREF.search(match[0][:2000])):
            continue
        label = visible(body[match.end():match.end() + 300].partition("</a")[0])
        try:
            target = urljoin(address, html.unescape(link[1]))
            parts = urlsplit(target)
        except ValueError:
            continue
        if parts.scheme == "https" and (parts.netloc == host or parts.netloc.endswith(f".{host}")) \
                and DOCUMENTATION.search(f"{parts.netloc} {parts.path}"):
            links[target] = min(links.get(target, True), not mentions(f"{parts.path} {label}"))
    found = []
    for target in sorted(links, key=lambda target: (links[target], len(target), target))[:2]:
        try:
            status, _, page = fetch_page(target)
        except (Unavailable, ValueError):
            continue
        if status == 200:
            found.append({"url": target, "mentions": mentions(visible(page))})
    return max(found, key=lambda page: page["mentions"], default=None)


def page_facts(url):
    status, final, body = fetch_page(url)
    if status in (404, 410):
        return {"state": "gone", "status": status}
    if status != 200:
        raise Unavailable(f"the page answered {status}")
    text = visible(body)
    dates = re.findall(r'"date(?:Modified|Published)"\s*:\s*"(\d{4}-\d\d-\d\d)|<time\b[^<>]*?\bdatetime="(\d{4}-\d\d-\d\d)|'
                       r'(?:modified|published)_time"\s+content="(\d{4}-\d\d-\d\d)', body)
    today = str(now().date())
    repositories = re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)", body)
    return {"state": "ok", "final": final, "title": title_of(body),
            "mentions": mentions(text), "length": len(text),
            "data": "says" if PROMISE.search(text) else "policy" if POLICY.search(text) else "silent",
            "prices": bool(PRICES.search(text)),
            "dated": max((date for found in dates for date in found if date and date <= today), default=None),
            "repositories": sorted({slug.removesuffix(".git") for slug in repositories})[:20],
            "documentation": documentation(final, body)}


def registry_facts(namespace, name):
    status, _, body = fetch_page(f"https://registry.terraform.io/v1/providers/{namespace}/{name}")
    terraform = json.loads(body) if status == 200 else {}
    if status not in (200, 404):
        raise Unavailable(f"the Terraform Registry answered {status}")
    status, _, body = fetch_page(
        f"https://api.opentofu.org/registry/docs/providers/{namespace.lower()}/{name}/index.json")
    versions = json.loads(body).get("versions", []) if status == 200 else []
    if status not in (200, 404):
        raise Unavailable(f"the OpenTofu Registry answered {status}")
    return {"state": "ok", "terraform": terraform.get("version"), "published": terraform.get("published_at"),
            "downloads": terraform.get("downloads"), "opentofu": versions[0]["id"] if versions else None}


def github_slug(url):
    parts = urlsplit(url)
    path = [part for part in parts.path.split("/") if part]
    if parts.netloc.lower() in ("github.com", "www.github.com") and len(path) >= 2:
        return f"{path[0]}/{path[1].removesuffix('.git')}"
    return None


class Inspector:
    """Turn evidence about a project into checks. It reports facts and never recommends."""

    def __init__(self, store, listed=()):
        self.store = store
        self.listed = {entry.name.lower(): entry for entry in listed if len(entry.name) > 4}

    def prefetch(self, entries):
        """Read the repositories that are due together. Whatever is still missing is read on its own later."""
        slugs = dict.fromkeys(slug for entry in entries if (slug := github_slug(entry.url)))
        due = [slug for slug in slugs if not self.store.cached(f"repo:{slug}")]
        if not due or self.store.offline:
            return
        try:
            for slug, facts in read_projects(due, self.store).items():
                self.store.keep(f"repo:{slug}", facts)
        except QuotaUsed:
            raise
        except Exception as error:  # one odd project must not stop the others
            print(f"Reading projects one by one: {type(error).__name__}", file=sys.stderr)

    def project(self, slug):
        return self.store.evidence(f"repo:{slug}", lambda: read_projects([slug], self.store)[slug])

    def __call__(self, entry):
        slug = github_slug(entry.url)
        return self.repository(entry, slug) if slug else self.page(entry)

    def repository(self, entry, slug):
        item = self.project(slug)
        facts, seen = item["value"], item["checked"]
        home = f"https://github.com/{slug}"
        if facts["state"] in ("gone", "lost"):
            gone = check(CONCERN, "The repository was not found." if facts["state"] == "gone" else
                         "The repository could not be read for over a month.", INSPECTED, [source(home, seen)], {"found": False})
            return {"maintenance": gone, "usability": gone}
        if facts["state"] != "ok":
            missing = check(UNKNOWN, "The repository could not be read. That says nothing about the project.")
            return {"maintenance": missing, "usability": missing}
        path = [part for part in urlsplit(entry.url).path.split("/") if part][2:]
        readme, address, read = facts["readme"], home, seen
        if path:
            inside = self.document(slug, path)
            readme, address, read = inside["value"].get("readme"), inside["value"].get("url"), inside["checked"]
            if inside["value"]["state"] == "unavailable":
                return {"maintenance": self.upkeep(slug, facts, seen),
                        "usability": check(UNKNOWN, "The linked path could not be read. That says nothing about the project.")}
        result = {"maintenance": self.upkeep(slug, facts, seen), "safety": self.terms(facts, seen, home)}
        if "fork" in facts:
            copy = {"fork": facts["fork"]}
            result["value"] = check(CONCERN, f"The repository is a fork of {facts['fork']}. Find out what it adds.", INSPECTED,
                                    [source(home, seen)], copy) if facts["fork"] else \
                check(UNKNOWN, "No reviewer has compared it with the closest entries.", facts=copy)
        if readme is None:
            result["usability"] = check(UNKNOWN, "The linked path has no document that could be read. Open it.", INSPECTED,
                                        [source(entry.url, seen)], {"found": True, "document": False})
            return result
        proof = [source(address, read)]
        result["usability"] = self.usability(slug, facts, seen) if not path else self.guidance(readme, proof)
        result["usability"]["facts"] |= {"found": True, "document": True}
        result["purpose"] = self.relevance(mentions(readme), len(readme), "README", proof)
        wrong, untraced = self.contradictions(entry, facts, readme), self.untraced(entry, facts, readme)
        found = {"contradictions": wrong, "words not in the README": untraced}
        if wrong:
            result["accuracy"] = check(CONCERN, " ".join(wrong), DOCUMENTED, proof, found)
        elif untraced:
            result["accuracy"] = check(
                UNKNOWN, "Not found in the README or documented resources, so check these words first: "
                + ", ".join(untraced[:8]) + ".", DOCUMENTED, proof, found)
        else:
            result["accuracy"] = check(UNKNOWN, "No reviewer has compared the claims with the project.", facts=found)
        return result

    @staticmethod
    def terms(facts, seen, home):
        """Report the license and any AI service in the README. What a project runs has to be read."""
        services = sorted({name for name in AI_SERVICE.findall(facts["readme"])})
        text = f"License {facts['license']}." if facts["license"] else "No license was detected, so reuse may not be allowed."
        if services:
            text += f" The README names {', '.join(services[:3])}. Find out what is sent."
        return check(UNKNOWN, f"{text} No reviewer has recorded what it runs, reads or sends.", INSPECTED,
                     [source(home, seen)], {"license": facts["license"], "names an AI service": bool(services)})

    def document(self, slug, path):
        """Read what a link inside a repository points at: /tree/<revision>/<path> or /blob/..."""
        if len(path) < 3 or path[0] not in ("tree", "blob") or ".." in path:
            return {"checked": "", "value": {"state": "missing"}}
        kind, revision, inner = path[0], path[1], "/".join(path[2:])
        return self.store.evidence(f"path:{slug}/{'/'.join(path)}", lambda: path_facts(slug, kind, revision, inner))

    @staticmethod
    def relevance(count, length, place, evidence):
        """Report how much a document says about Terraform. Whether that is enough is a judgment."""
        times = "only once" if count == 1 else f"{count} times"
        reason = f"The {place} mentions Terraform or OpenTofu {times}." if count else \
            f"The {place} never mentions Terraform or OpenTofu."
        amount = {"mentions of Terraform": "none" if not count else "one" if count == 1 else "several"}
        if count <= 1 and length >= 2000:  # a short document says too little about anything
            return check(CONCERN, f"{reason} Find out whether support for it is central or optional.", DOCUMENTED,
                         evidence, amount)
        return check(UNKNOWN, f"{reason} No reviewer has recorded who this helps, and how.", DOCUMENTED, evidence, amount)

    def contradictions(self, entry, facts, readme):
        """Compare specific claims in the description with what the project documents."""
        described = entry.text.split("](", 1)[1].partition(")")[2]
        prose = re.sub(r"\[[^\]]*\]\([^)]*\)|:\w+:", " ", described)
        found = []
        if facts["resources"] and kind_of(entry.section, entry.name, entry.url) == "provider":
            documented = " ".join(facts["resources"])
            if missing := [name for name, pattern in MANAGED.items()
                           if re.search(rf"\b{name.rstrip('s')}s?\b", prose, re.I) and not pattern.search(documented)]:
                found.append(f"No documented resource or data source matches: {', '.join(missing)}.")
        for part, whole in PART_OF.findall(readme):
            if int(part) < int(whole) and re.search(rf"\b{whole}\b", prose) and not re.search(rf"\b{part}\b", prose):
                found.append(f"The entry says {whole}, but the README says {part} of {whole}.")
                break
        for claimed in re.findall(r"\b(?:archived|abandoned) ([\w.-]+)", prose, re.I):
            other = self.listed.get(claimed.lower().rstrip("."))
            if other and (slug := github_slug(other.url)):
                state = self.project(slug)["value"]
                if state["state"] == "ok" and not state["archived"]:
                    found.append(f"The entry calls {other.name} archived or abandoned, but its repository is not archived.")
        return found

    @staticmethod
    def upkeep(slug, facts, seen, prefix=""):
        """Say whether a repository is where the project lives now."""
        home = f"https://github.com/{slug}"
        latest = facts["releases"][0] if facts["releases"] else None
        note = f"last push {facts['pushed'][:10]}, {facts['stars']} stars"
        state = "; ".join([f"latest release {latest['tag']}" if latest else "no releases",
                           f"{facts['tests']} test files", f"license {facts['license'] or 'not detected'}"])
        major = latest and re.search(r"\d+", latest["tag"])
        found = {"found": True, "home": facts["name"].lower(), "archived": facts["archived"],
                 "release line": major[0] if major else "other" if latest else None}
        if facts["name"].lower() != slug.lower():
            return check(CONCERN, f"The repository moved to {facts['name']}.", INSPECTED,
                         [source(f"https://github.com/{facts['name']}", seen, note)], found)
        if facts["archived"]:
            return check(CONCERN, "The repository is archived.", INSPECTED, [source(home, seen, note)], found)
        found["says it is abandoned"] = bool(ABANDONED.search(facts["readme"][:4000]))
        if found["says it is abandoned"]:
            return check(CONCERN, "The README seems to say that the project is no longer maintained.", DOCUMENTED,
                         [source(home, seen, note)], found)
        return check(VERIFIED, f"{prefix}Not archived or moved; {state}.", INSPECTED, [source(home, seen, note)], found)

    def usability(self, slug, facts, seen):
        readme = f"https://github.com/{slug}/blob/{facts['commit'] or 'HEAD'}/{facts['readme_path'] or ''}"
        namespace, name = slug.split("/")
        registries = {}
        if name.startswith("terraform-provider-"):
            name = name.removeprefix("terraform-provider-")
            item = self.store.evidence(f"registry:{namespace}/{name}", lambda: registry_facts(namespace, name))
            registry = item["value"]
            places = [f"{label} {registry[key]}" for key, label in (
                ("terraform", "the Terraform Registry as"), ("opentofu", "the OpenTofu Registry as")) if registry.get(key)]
            if registry["state"] == "ok":
                registries = {"registries": [key for key in ("terraform", "opentofu") if registry.get(key)]}
            if places:
                return check(VERIFIED, f"Published on {' and '.join(places)}, with {len(facts['resources'])} "
                             "documented resources and data sources. Not run.", INSPECTED,
                             [source(f"https://registry.terraform.io/providers/{namespace}/{name}", item["checked"])],
                             registries)
        result = self.guidance(facts["readme"], [source(readme, seen)])
        result["facts"] |= registries
        return result

    @staticmethod
    def guidance(readme, evidence):
        install = any(re.search(r"\b(?:install|getting started|quick ?start|usage|set ?up|try it|run (?:it )?locally)",
                                line[:200], re.I) for line in readme.splitlines() if line.startswith("#"))
        example = "```" in readme
        shown = {"install steps": bool(install), "an example": example}
        if all(shown.values()):
            return check(VERIFIED, "The README documents how to get it and shows an example. Not run.", DOCUMENTED,
                         evidence, shown)
        lacking = " or ".join(name for name, found in shown.items() if not found)
        return check(UNKNOWN, f"The README does not obviously show {lacking}.", DOCUMENTED, evidence, shown)

    @staticmethod
    def untraced(entry, facts, readme):
        known = set(words(readme)) | set(words(" ".join(facts["resources"]).replace("_", " ").replace("-", " ")))
        described = entry.text.split("](", 1)[1].partition(")")[2]
        missing = []
        for word in re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", re.sub(r"\]\([^)]*\)|:\w+:", " ", described)):
            stem = words(word)
            if stem and stem[0] not in known and word.lower() not in missing:
                missing.append(word.lower())
        return missing

    def page(self, entry):
        item = self.store.evidence(f"page:{entry.url}", lambda: page_facts(entry.url))
        facts, seen = item["value"], item["checked"]
        evidence = [source(entry.url, seen)]
        if facts["state"] in ("gone", "lost"):
            gone = check(CONCERN, f"The page answered {facts['status']}." if facts["state"] == "gone" else
                         "The page could not be read for over a month.", INSPECTED, evidence, {"found": False})
            return {"maintenance": gone, "usability": gone}
        if facts["state"] != "ok":
            missing = check(UNKNOWN, "The page could not be read. That says nothing about the project.")
            return {"maintenance": missing, "usability": missing}

        guide = facts["documentation"]
        covered = {"found": True, "Terraform documentation": bool(guide and guide["mentions"] >= 5)}
        if covered["Terraform documentation"]:
            usability = check(VERIFIED, f"Its public documentation covers Terraform ({guide['mentions']} mentions). Not run.",
                              DOCUMENTED, [source(guide["url"], seen)], covered)
        elif facts["mentions"] >= 10 and kind_of(entry.section, entry.name, entry.url) == "learning":
            usability = check(VERIFIED, f"The page is public and covers Terraform ({facts['mentions']} mentions). "
                              "Its quality was not judged.", DOCUMENTED, evidence, covered)
        else:
            usability = check(UNKNOWN, "No public documentation about its Terraform support was found from this page. "
                              "Try it to confirm that it works.", INSPECTED, evidence, covered)
        result = {"maintenance": self.page_upkeep(entry, facts, seen, evidence), "usability": usability,
                  "purpose": self.relevance(facts["mentions"], facts["length"], "page", evidence)}
        kind = kind_of(entry.section, entry.name, entry.url)
        if "data" in facts:  # read since the reader looks for this
            said = {"says": "The page says something about where files or data go. Check that it holds.",
                    "policy": "The page has a privacy or security policy, but does not say what happens to state, plans or "
                              "credentials.",
                    "silent": "The page does not say what happens to the files or accounts it is given."}[facts["data"]]
            if kind in ("tool", "platform"):  # a course is not given anything worth protecting
                result["safety"] = check(UNKNOWN, said, DOCUMENTED, evidence, {"data handling": facts["data"]})
            unmarked = facts["prices"] and MARKER not in entry.text
            result["disclosure"] = check(UNKNOWN, "The page mentions prices, and the entry has no paid marker. "
                                         "Find out which part is free." if unmarked else "", DOCUMENTED, evidence,
                                         {"prices": facts["prices"]})
        return result

    def page_upkeep(self, entry, facts, seen, evidence):
        def host(url):
            return urlsplit(url).netloc.lower().removeprefix("www.")

        def plain(text):
            return re.sub(r"[^a-z0-9]", "", text.lower())
        found = {"found": True, "site": host(facts["final"])}
        if host(facts["final"]) != host(entry.url):
            return check(CONCERN, f"The page redirects to {host(facts['final'])}.", INSPECTED, evidence, found)
        for slug in facts["repositories"]:
            # Pages link to many repositories. Only one that shares the entry's name is its own.
            if any(len(plain(part)) > 4 and plain(part) in plain(entry.name) for part in slug.split("/")):
                item = self.project(slug)
                if item["value"]["state"] == "ok":
                    return self.upkeep(slug, item["value"], item["checked"], f"The page links to {slug}. ")
        if facts["dated"]:
            return check(VERIFIED, f"The page responds and is dated {facts['dated']}.", INSPECTED, evidence, found)
        return check(UNKNOWN, "The page responds. Whether it is maintained was not checked.", INSPECTED, evidence, found)


class Mirror:
    """A bare clone in the data directory, so the maintainer's checkout is never touched."""

    def __init__(self, root, repository):
        self.path, self.remote = Path(root) / "repo.git", f"https://github.com/{repository}.git"
        self.shown = {}
        if not self.path.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(self.path)], check=True)

    def git(self, *arguments, ok=(0,)):
        result = subprocess.run(["git", "-C", str(self.path), *arguments], capture_output=True)
        if result.returncode not in ok:
            raise Unavailable(f"git {arguments[0]} failed: {result.stderr.decode('utf-8', 'replace').strip()[-200:]}")
        return result.returncode, result.stdout.decode("utf-8", "replace")

    def update(self, numbers):
        self.git("fetch", "-q", "--no-tags", self.remote, f"+refs/heads/{BRANCH}:refs/heads/{BRANCH}",
                 *(f"+refs/pull/{number}/head:refs/pull/{number}" for number in numbers))

    def heads(self):
        """Return the commit of every fetched pull request."""
        lines = self.git("for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/pull")[1].splitlines()
        return dict(line.split() for line in lines)

    def has(self, commit):
        return self.git("cat-file", "-e", f"{commit}^{{commit}}", ok=(0, 1, 128))[0] == 0

    def show(self, revision, path="README.md"):
        """Return a file at a commit or tree. Neither ever changes, so each is read once."""
        if (revision, path) not in self.shown:
            self.shown[revision, path] = self.git("show", f"{revision}:{path}")[1]
        return self.shown[revision, path]

    def merge(self, base, head):
        """Return (before, after, conflict) revisions. A conflict yields the proposal, not a fake merge."""
        code, output = self.git("merge-tree", "--write-tree", base, head, ok=(0, 1))
        if code == 0:
            return base, output.split()[0], False
        return self.git("merge-base", base, head)[1].strip(), head, True

    def other_files(self, before, after):
        return changed_files(lambda *arguments: self.git(*arguments)[1], before, after)


class Links:
    """Run the repository's own link check on what each merge adds, once per link."""

    def __init__(self, store, mirror, base):
        self.store = store
        self.available = bool(shutil.which("lychee"))
        self.directory = tempfile.TemporaryDirectory()
        self.config = Path(self.directory.name) / "lychee.toml"
        self.config.write_text(mirror.show(base, "lychee.toml"))
        self.empty = Path(self.directory.name) / "empty.toml"
        self.empty.write_text("")

    def read(self, markdown):
        """Return the links and the broken anchors of one README version."""
        def scan():
            path = Path(self.directory.name) / f"{digest(markdown)}.md"
            path.write_text(markdown)
            return {"state": "ok", "urls": sorted(check_new_links.extract_urls(path, self.empty)),
                    "broken": sorted(check_new_links.broken_anchors(path, self.empty))}
        if not self.available and not self.store.cached(f"scan:{digest(markdown)}"):
            return None
        value = self.store.evidence(f"scan:{digest(markdown)}", scan)["value"]
        return value if value["state"] == "ok" else None

    def check(self, urls):
        """Check links that have no fresh result, in one Lychee run."""
        due = [url for url in sorted(urls) if not self.store.cached(f"link:{url}")]
        if not due or self.store.offline or not self.available:
            return
        try:
            found = self.look(due)
        except (ValueError, OSError):  # an address that Lychee spells differently spoils the report for all of them
            found = {}
            for url in due:
                try:
                    found |= self.look([url])
                except (ValueError, OSError):
                    found[url] = {"state": "review"}
        for url, value in found.items():
            self.store.keep(f"link:{url}", value)

    def look(self, urls):
        """Return the state of each link. A server that is down today is not a dead link."""
        failures, review = check_new_links.check_urls(urls, self.config)
        found = {url: {"state": "review" if url in review else "ok"} for url in urls}
        for url in urls:
            if failure := next((item for item in failures if item.startswith(f"{url}: ")), None):
                why = failure.removeprefix(f"{url}: ")
                # Lychee repeats the address in network errors, and addresses can contain numbers too.
                gone = re.match(r"Rejected status code: 4\d\d\b", why)
                found[url] = {"state": "failed", "why": why} if gone else {"state": "review"}
        return found

    def result(self, before, after):
        old, new = self.read(before), self.read(after)
        if old is None or new is None:
            return None
        urls = sorted(set(new["urls"]) - set(old["urls"]))
        failures = [f"#{anchor}: no matching heading" for anchor in sorted(set(new["broken"]) - set(old["broken"]))]
        failures += [f"{url}: not https" for url in urls if urlsplit(url).scheme != "https"]
        review, missing = [], []
        for url in urls:
            item = self.store.cached(f"link:{url}")
            state = item["value"]["state"] if item else "missing"
            if state == "failed":
                failures.append(f"{url}: {item['value']['why']}")
            elif state == "review":
                review.append(url)
            elif state == "missing":
                missing.append(url)
        status = "failed" if failures else "incomplete" if missing else "review" if review else "passed"
        return {"status": status, "failures": failures, "review": review, "missing": missing, "new": len(urls)}


def open_pulls(repository):
    owner, name = repository.split("/")
    pulls, after = [], None
    while True:
        page = graphql(PULLS, owner=owner, name=name, after=after)["repository"]["pullRequests"]
        pulls += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return {str(pull["number"]): pull for pull in pulls}
        after = page["pageInfo"]["endCursor"]


def workflows(pull):
    """Return the latest state of each workflow for the head of a pull request."""
    latest = {}
    for commit in pull.pop("commits", {}).get("nodes", []):
        for suite in commit["commit"]["checkSuites"]["nodes"]:
            run = suite["workflowRun"]
            if not run or run["event"] != "pull_request":
                continue
            run = {"name": run["workflow"]["name"], "url": run["url"], "created": run["createdAt"],
                   "updated": run["updatedAt"], "jobs": suite["checkRuns"]["totalCount"],
                   "state": (suite["conclusion"] or suite["status"]).lower()}
            # Two events for one commit cancel each other, so a cancelled run never hides a finished one.
            if run["name"] not in latest or recency(run) > recency(latest[run["name"]]):
                latest[run["name"]] = run
    return {name: describe_run(run) for name, run in latest.items()}


def recency(run):
    return run["state"] != "cancelled", run["created"]


def describe_run(run):
    state = {"url": run["url"], "created": run["created"], "state": run["state"]}
    if state["state"] == "action_required":
        state |= {"state": "approval", "deadline": (when(run["created"]) + APPROVAL_WINDOW).isoformat()}
    elif state["state"] == "failure" and not run["jobs"]:
        # Nothing ran. GitHub ends runs that wait 30 days, and runs whose pull request closes.
        waited = when(run["updated"]) - when(run["created"])
        state["state"] = "expired" if waited >= APPROVAL_WINDOW - timedelta(days=1) else "cancelled"
    return state


def hosted(states):
    """Reduce a pull request's workflows to the state that needs attention first."""
    order = ("failure", "approval", "expired", "cancelled", "in_progress", "queued")
    kinds = {state["state"] for state in states.values()}
    open_ = kinds - {"success", "neutral", "skipped"}  # anything GitHub adds later is not taken for green
    overall = next((kind for kind in order if kind in open_), min(open_, default="success")) if kinds else "none"
    deadlines = [state["deadline"] for state in states.values() if "deadline" in state]
    return {"state": overall, "deadline": min(deadlines, default=None), "workflows": states}


def human_review(pull):
    """Return the latest verdict by someone other than the author, and whether it covers the head."""
    author = (pull["author"] or {}).get("login")
    verdicts = [review for review in pull["reviews"]["nodes"]
                if review["state"] in ("APPROVED", "CHANGES_REQUESTED") and review.get("authorAssociation") in MAINTAINERS
                and (review["author"] or {}).get("login") not in (None, author)]
    # A later approval by someone else, or an updated branch, does not settle an objection.
    latest = {review["author"]["login"]: review["state"] for review in verdicts}
    objections = sorted(name for name, state in latest.items() if state == "CHANGES_REQUESTED")
    if not verdicts:
        return {"state": "none", "objections": []}
    last = verdicts[-1]
    return {"state": last["state"].lower(), "by": last["author"]["login"], "date": last["submittedAt"][:10],
            "objections": objections, "current": (last["commit"] or {}).get("oid") == pull["headRefOid"]}


def activity(pull):
    """Say when the author last spoke, when a maintainer last did, and when it was last reopened."""
    author = (pull["author"] or {}).get("login")
    said = {True: [], False: []}
    for item in [*pull.get("comments", {}).get("nodes", []), *pull["reviews"]["nodes"]]:
        who = item["author"] or {}
        own = who.get("login") == author
        if (own or item.get("authorAssociation") in MAINTAINERS) and who.get("__typename") != "Bot" \
                and (moment := item.get("createdAt") or item.get("submittedAt")):
            said[own].append(moment)
    replied, asked = max(said[True], default=None), max(said[False], default=None)
    reopened = [node["createdAt"] for node in pull.get("timelineItems", {}).get("nodes", [])]
    return {"replied": replied, "asked": asked if asked and asked > (replied or "") else None,
            "reopened": max(reopened, default=None)}


class Review:
    def __init__(self, arguments):
        self.repository = arguments.repository
        self.store = Store(arguments.data, arguments.offline, arguments.refresh)
        self.mirror = Mirror(arguments.data, arguments.repository)
        self.listings = {}
        self.unread = {}  # pull requests that could not be read, and why

    def refresh(self):
        """Read the open pull requests and their workflow states. Return what the last run saw."""
        before = self.store.read("snapshot.json", {"pulls": {}})
        if self.store.offline:
            if not before["pulls"]:
                sys.exit("No saved snapshot. Run once without --offline.")
            return before, before
        pulls = open_pulls(self.repository)
        self.mirror.update(pulls)
        # A push between the two requests would pair a description with the wrong commit.
        heads = self.mirror.heads()
        if any(heads.get(number) != pull["headRefOid"] for number, pull in pulls.items()):
            fresh = open_pulls(self.repository)
            pulls = {number: fresh.get(number, pull) for number, pull in pulls.items()}
        states = {number: workflows(pull) for number, pull in pulls.items()}
        snapshot = {"read": now().isoformat(), "repository": self.repository, "pulls": pulls, "runs": states,
                    "base": self.mirror.git("rev-parse", f"refs/heads/{BRANCH}")[1].strip()}
        self.store.write("snapshot.json", snapshot)
        return before, snapshot

    def alone(self, number, step, *arguments):
        """Run one step for one pull request. What a submission contains must not stop the other reviews."""
        try:
            return step(*arguments)
        except QuotaUsed:
            raise
        except Exception as error:
            self.unread[number] = f"{type(error).__name__}: {error}"[:200]
            return None

    def proposal(self, number, base, head):
        """Return the README before and after a pull request, and the entries that it adds or changes."""
        if self.heads.get(number) != head and not self.mirror.has(head):
            raise Unavailable("the commits were not available")
        before, after, conflict = self.mirror.merge(base, head)
        old, new = self.mirror.show(before), self.mirror.show(after)
        entries = [change.entry for change in compare(parse(old), parse(new)) if change.kind != "removed"]
        return {"before": old, "after": new, "conflict": conflict, "merge": after, "entries": entries,
                "changes": self.mirror.other_files(before, after)}

    def added_urls(self, links, proposal):
        before, after = (links.read(proposal[side]) for side in ("before", "after"))
        return set(after["urls"]) - set(before["urls"]) if before and after else set()

    def run(self):
        """Review every open pull request against master and each other, and write the report."""
        previous, snapshot = self.refresh()
        base, self.heads = snapshot["base"], self.mirror.heads()
        proposals = {number: self.alone(number, self.proposal, number, base, pull["headRefOid"])
                     for number, pull in snapshot["pulls"].items()}
        read = {number: proposal for number, proposal in proposals.items() if proposal}
        links = Links(self.store, self.mirror, base)
        links.check(set().union(*(self.alone(number, self.added_urls, links, proposal) or set()
                                  for number, proposal in read.items())))
        inspector = Inspector(self.store, parse(self.mirror.show(base)))
        inspector.prefetch([entry for proposal in read.values() for entry in proposal["entries"][:MOST_ENTRIES]])

        def inspect(item):
            for entry in item[1]["entries"][:MOST_ENTRIES]:
                self.alone(item[0], inspector, entry)
        with ThreadPoolExecutor(6) as pool:  # Fill the cache in parallel; records are built from it below.
            list(pool.map(inspect, read.items()))
        records = {number: self.alone(number, self.record, number, snapshot, proposals, links, inspector)
                   or self.record(number, snapshot, {**proposals, number: None}, links, inspector) for number in proposals}
        links.directory.cleanup()
        old_records = self.store.read("records.json", {})
        self.decide(records, old_records, snapshot)
        for number, record in records.items():
            record["changed"] = self.changed(old_records.get(number), record)
        self.store.write("records.json", records)
        news = {"added": sorted(set(snapshot["pulls"]) - set(previous["pulls"]), key=int),
                "closed": sorted(set(previous["pulls"]) - set(snapshot["pulls"]), key=int)}
        self.store.write("report/reviews.json", {"read": snapshot["read"], "base": snapshot["base"],
                                                 "checklist": CHECKLIST, "news": news, "records": records})
        review_report.write(self.store.root / "report", snapshot, records, news)
        return records

    def decisions(self):
        """Read the recorded decisions, converting older ones. The first conversion keeps a copy."""
        stored = self.store.read("decisions.json", {})
        if any("outcome" not in decision for decision in stored.values()) and not self.store.read("decisions.v1.json"):
            self.store.write("decisions.v1.json", stored)
        return {number: review_decisions.upgrade(decision) for number, decision in stored.items()}

    def replace(self, changes):
        """Save decisions to be pinned by the next run, and keep a line about each one they replace.

        Return why nothing was saved, or None. A decision is based on the last report, so there has to be one.
        """
        decisions, seen = self.decisions(), self.store.read("records.json", {})
        for number, decision in changes.items():
            if seen.get(number, {}).get("schema") != SCHEMA:
                return f"#{number}: review it first, then decide"
            if unknown := [other for other in map(str, decision.get("compared", [])) if other not in seen]:
                return f"#{number}: compared with {', '.join(unknown)}, which is not in the last report"
            if problem := review_decisions.invalid(decision, seen[number]):
                return f"#{number}: {problem}"
            history = []
            if old := decisions.get(number):
                history = [*old.get("history", []), {"outcome": old["outcome"], "recommendation": old["recommendation"],
                                                     "date": old.get("reviewed", {}).get("date")}]
            decisions[number] = {name: value for name, value in decision.items() if name != "reviewed"} | {"history": history}
        self.store.write("decisions.json", decisions)
        return None

    def decide(self, records, old_records, snapshot):
        """Pin new decisions to what the reviewer read, and compare the others with what is true now."""
        if os.environ.get("GITHUB_ACTIONS") == "true":
            decisions = {}  # Reports from Actions are public, and decisions are working notes.
        else:
            decisions = self.decisions()
        listed = self.listed(snapshot["base"])
        for number, decision in decisions.items():
            if number in records and "reviewed" not in decision:
                # The reviewer read the last report, so a push since then must show up as a change.
                read = old_records.get(number, {}).get("schema") == SCHEMA
                seen = old_records if read else records
                unknown = [other for other in map(str, decision.get("compared", [])) if other not in seen]
                problem = f"compared with {', '.join(unknown)}, which is not open" if unknown else None
                if problem := problem or review_decisions.invalid(decision, seen[number]):
                    print(f"decisions.json: #{number} is not used: {problem}", file=sys.stderr)
                    records[number]["gaps"].append(f"The recorded decision is not used: {problem}.")
                    continue
                was = self.listed(seen[number]["revision"]["base"]) or listed
                decision["reviewed"] = review_decisions.pin(seen[number], seen, decision, was)
        if decisions:
            self.store.write("decisions.json", decisions)
        for number, record in records.items():
            for item in record["items"]:
                item["checks"] = json.loads(json.dumps(item["inspected"]))
            decision = decisions.get(number)
            decision = decision if decision and "reviewed" in decision else None
            base = decision and decision["reviewed"].get("base")
            review_decisions.apply(record, records, decision, listed, self.listed(base) if base else None)

    def listed(self, base):
        """Index the README of a commit on master, or return None when the commit is not available."""
        if base not in self.listings:
            self.listings[base] = review_decisions.listing(parse(self.mirror.show(base))) if self.mirror.has(base) else None
        return self.listings[base]

    def record(self, number, snapshot, proposals, links, inspector):
        pull, proposal = snapshot["pulls"][number], proposals[number]
        author = pull["author"] or {"login": "ghost", "__typename": "User"}
        submission = {"number": pull["number"], "title": pull["title"], "url": pull["url"], "body": pull["body"],
                      "author": author["login"], "bot": author["__typename"] == "Bot", "draft": pull["isDraft"],
                      "association": pull.get("authorAssociation"), "base": snapshot["base"], "head": pull["headRefOid"]}
        rivals = [{"name": entry.name, "url": entry.url, "text": entry.text, "section": entry.section, "where": f"#{other}"}
                  for other, item in proposals.items() if item and other != number for entry in item["entries"]]
        if proposal:
            submission["merge"] = None if proposal["conflict"] else proposal["merge"]
            record = assess(submission, proposal["before"], proposal["after"], proposal["changes"],
                            conflict=proposal["conflict"], listed=self.mirror.show(snapshot["base"]), rivals=rivals,
                            links=links.result(proposal["before"], proposal["after"]),
                            inspect=lambda entry: inspector(entry) if entry in proposal["entries"][:MOST_ENTRIES] else {})
            if len(proposal["entries"]) > MOST_ENTRIES:
                record["gaps"].append(f"Only the first {MOST_ENTRIES} projects were opened.")
        else:
            record = assess(submission, "", "", rivals=rivals)
            record |= {"merge": "unknown", "gaps": [f"Nothing was reviewed. {self.unread.get(number, '')}"],
                       "next": {"by": "maintainer", "action": "Read it by hand. The review could not: "
                                                              f"{self.unread.get(number, 'unknown reason')}."}}
        for item in record["items"]:
            item["inspected"] = item["checks"]
        record["metadata"] = digest(pull["title"], (pull["body"] or "").split(), pull["isDraft"])
        record |= activity(pull)
        record["hosted"] = hosted(snapshot["runs"].get(number, {}))
        record["human"] = human_review(pull)
        record |= {"created": pull["createdAt"], "read": snapshot["read"]}
        if found := problems(record):
            record["gaps"] += [f"The record is malformed: {problem}" for problem in found]
        return record

    @staticmethod
    def changed(old, new):
        """Name the inputs that differ from the last run, so a quiet run can be seen to be quiet."""
        if not old or old.get("schema") != SCHEMA:
            return ["new"]
        parts = {
            "base": lambda record: record["revision"]["base"], "branch": lambda record: record["revision"]["head"],
            "description": lambda record: record["metadata"], "checklist": lambda record: record["checklist"],
            "evidence": lambda record: [[item["basis"] for item in record["items"]], record["links"]],
            "similar submissions": lambda record: [(item["closest"] or {}).get("pulls") for item in record["items"]],
            "workflows": lambda record: record["hosted"], "review": lambda record: record["human"],
            "decision": lambda record: record["decision"],
        }
        return [name for name, part in parts.items() if part(old) != part(new)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("numbers", nargs="*", type=int, help="pull requests to show; all of them are reviewed")
    parser.add_argument("--all", action="store_true", help="only write the report")
    parser.add_argument("--offline", action="store_true", help="use only saved data")
    parser.add_argument("--refresh", action="store_true", help="read all evidence again")
    parser.add_argument("--decide", choices=OUTCOMES, help="record a decision for one pull request")
    parser.add_argument("--confirm", metavar="NOTE", help="keep the recorded decisions after another look, and say why")
    parser.add_argument("--action", help="next action to record with --decide")
    parser.add_argument("--set", action="append", default=[], metavar="FIELD=TEXT",
                        help="another decision field: recommendation, for, against, uncertain, change, question, "
                             "draft, suggested, hold, independent or revisit")
    parser.add_argument("--answer", action="append", default=[], metavar="[PROJECT:]CHECK=TEXT",
                        help="what you found for a check, such as purpose, value or usability")
    parser.add_argument("--entry", action="append", default=[], metavar="NAME=OUTCOME",
                        help="the outcome for one project of a pull request that adds several")
    parser.add_argument("--compared", nargs="+", type=int, metavar="NUMBER", help="open pull requests it was weighed against")
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--data", default=os.environ.get("AWESOME_TF_REVIEWS",
                                                         Path.home() / ".local/share/awesome-tf-reviews"))
    arguments = parser.parse_args()
    if arguments.all == bool(arguments.numbers):
        parser.error("name pull requests, or use --all")
    if arguments.decide and len(arguments.numbers) != 1:
        parser.error("--decide needs exactly one pull request")
    review = Review(arguments)
    fields = dict(item.split("=", 1) for item in arguments.set)
    if arguments.entry:
        fields["entries"] = {name: {"outcome": outcome} for name, _, outcome in (item.rpartition("=") for item in arguments.entry)}
    if arguments.compared:
        fields["compared"] = arguments.compared
    changes = {}
    answers = {}
    for item in arguments.answer:
        place, _, text = item.partition("=")
        project, _, name = place.rpartition(":")
        kept = fields.setdefault("entries", {}).setdefault(project, {}).setdefault("checks", {}) if project else answers
        kept[name] = {"status": VERIFIED, "reason": text}
    if arguments.decide:
        changes = {str(arguments.numbers[0]): {"outcome": arguments.decide, "action": arguments.action, **fields}}
        changes[str(arguments.numbers[0])]["checks"] = answers
    elif arguments.confirm:
        decisions, seen = review.decisions(), review.store.read("records.json", {})
        if missing := [number for number in arguments.numbers if str(number) not in decisions]:
            parser.error(f"no decision to confirm for {', '.join(map(str, missing))}")
        for number in map(str, arguments.numbers):
            old = decisions[number].get("entries", {})
            entries = {name: {**old.get(name, {}), **new, "checks": {**old.get(name, {}).get("checks", {}), **new.get("checks", {})}}
                       for name, new in fields.get("entries", {}).items()}
            still = [other for other in decisions[number].get("compared", []) if str(other) in seen]
            changes[number] = {**decisions[number], "compared": still, "confirmed": arguments.confirm,
                               "checks": {**decisions[number].get("checks", {}), **answers}, **fields,
                               "entries": {**old, **entries}}
    if changes and (problem := review.replace(changes)):
        parser.error(problem)
    try:
        records = review.run()
    except (QuotaUsed, Unavailable) as error:
        sys.exit(f"Stopped: {error}")
    if unknown := [number for number in arguments.numbers if str(number) not in records]:
        sys.exit(f"Not an open pull request: {', '.join(map(str, unknown))}")
    for number in arguments.numbers:
        print(review_report.details(records[str(number)]))
    store = review.store
    print(f"{len(records)} open pull requests. Evidence: {len(store.fetched)} read, "
          f"{len(store.reused - store.fetched)} reused. GitHub: {usage['requests']} requests, "
          f"{usage['points']} query points. "
          f"Changed since the last run: {sum(bool(record['changed']) for record in records.values())}.",
          file=sys.stderr)
    print(f"Report: {store.root / 'report' / 'index.md'}", file=sys.stderr)


if __name__ == "__main__":
    main()
