#!/usr/bin/env python3
"""Review one open pull request, or all of them, and keep the evidence and decisions.

Everything here is read-only on GitHub. Submitted files, descriptions and pages are data:
they are fetched and compared, never run. Results go to a data directory outside the repository.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import check_new_links
from review_entries import assess, compare, parse
from review_model import (
    CHECKLIST, CONCERN, INSPECTED, QUEUES, TESTED, UNKNOWN, VERIFIED, check, problems, source, words)
import review_report

REPOSITORY = "shuaibiyy/awesome-tf"
BRANCH = "master"
FRESH = timedelta(days=7)
FRESH_PROBLEM = timedelta(days=1)  # look again soon at anything that failed or was blocked
APPROVAL_WINDOW = timedelta(days=30)

PULLS = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){
pullRequests(states:OPEN,first:50,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){
pageInfo{hasNextPage endCursor} nodes{number title body url isDraft createdAt updatedAt headRefOid
author{login __typename} reviews(last:20){nodes{author{login} state submittedAt commit{oid}}}
comments(last:1){totalCount nodes{author{login} createdAt}}}}}}"""


class Unavailable(Exception):
    """The answer could not be read. That says nothing about the project."""


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def when(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def api(path, *arguments):
    """Read from the GitHub API with gh. Return None for a definite 404."""
    for attempt in range(4):
        try:
            result = subprocess.run(["gh", "api", path, *arguments], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            return json.loads(result.stdout)
        if "HTTP 404" in result.stderr or "HTTP 451" in result.stderr:
            return None
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise Unavailable(f"GitHub API did not answer for {path.split('?')[0]}")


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
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        temporary.replace(path)

    def cached(self, key):
        """Return stored evidence that is still fresh enough to use, or None."""
        item = self.read(f"evidence/{digest(key)}.json")
        if not item:
            return None
        limit = FRESH if item["value"].get("state") == "ok" else FRESH_PROBLEM
        fresh = not self.refresh and now() - when(item["checked"]) < limit
        if self.offline or fresh or key in self.fetched:
            self.reused.add(key)
            return item
        return None

    def keep(self, key, value):
        self.fetched.add(key)
        item = {"key": key, "checked": now().isoformat(), "value": value}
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
        except (Unavailable, KeyError, TypeError, ValueError) as error:
            # Pages and registries are untrusted, so an odd answer must not stop the other reviews.
            value = {"state": "unavailable", "why": f"{type(error).__name__}: {error}"[:200]}
            # Keep older good evidence instead of replacing it with an outage.
            if (old := self.read(f"evidence/{digest(key)}.json")) and old["value"].get("state") == "ok":
                return old
        return self.keep(key, value)


def repository_facts(slug):
    repo = api(f"repos/{slug}")
    if repo is None:
        return {"state": "gone"}
    releases = api(f"repos/{slug}/releases?per_page=5") or []
    readme = api(f"repos/{slug}/readme") or {}
    tree = api(f"repos/{slug}/git/trees/HEAD?recursive=1") or {}
    paths = [item["path"] for item in tree.get("tree", [])]
    documented = re.compile(r"(?:^|/)docs/(?:resources|data-sources|r|d)/([\w-]+)\.(?:md|html\.markdown)$")
    return {
        "state": "ok", "name": repo["full_name"], "archived": repo["archived"],
        "license": (repo["license"] or {}).get("spdx_id"), "pushed": repo["pushed_at"],
        "commit": tree.get("sha"), "stars": repo["stargazers_count"],
        "releases": [{"tag": item["tag_name"], "date": item["published_at"], "assets": len(item["assets"])}
                     for item in releases if not item["draft"]],
        "readme": decode(readme.get("content", ""))[:60000], "readme_path": readme.get("path"),
        "files": len(paths),
        "tests": sum(bool(re.search(r"_test\.|\.tftest\.|(?:^|/)test_|\.(?:test|spec)\.|(?:^|/)tests?/", path))
                     for path in paths),
        "terraform_files": sum(path.endswith((".tf", ".tf.json", ".hcl", ".tofu")) for path in paths),
        "examples": sum(bool(re.search(r"(?:^|/)examples?/", path)) for path in paths),
        "workflows": sum(path.startswith(".github/workflows/") for path in paths),
        "resources": sorted({match[1] for path in paths if (match := documented.search(path))}),
    }


def decode(content):
    return base64.b64decode(content).decode("utf-8", "replace")


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Submitted pages choose where they redirect, so hold redirects to the same rule."""

    def redirect_request(self, request, stream, code, message, headers, address):
        if urlsplit(address).scheme != "https":
            raise Unavailable("the page redirects away from https")
        return super().redirect_request(request, stream, code, message, headers, address)


def fetch_page(url, limit=2_000_000):
    """Read a public page as text. Refuse anything that is not plain https."""
    if urlsplit(url).scheme != "https":
        raise Unavailable("only https pages are read")
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; awesome-tf review; +https://github.com/shuaibiyy/awesome-tf)",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5"})
    try:
        with urllib.request.build_opener(HttpsOnly).open(request, timeout=30) as response:
            return response.status, response.url, response.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.url or url, ""
    except (OSError, ValueError) as error:
        raise Unavailable(f"could not connect: {type(error).__name__}") from error


def page_facts(url):
    status, final, body = fetch_page(url)
    if status in (404, 410):
        return {"state": "gone", "status": status}
    if status != 200:
        raise Unavailable(f"the page answered {status}")
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    text = re.sub(r"<(script|style|noscript)\b.*?</\1>|<!--.*?-->|<[^>]+>", " ", body, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", text)
    return {"state": "ok", "final": final, "title": re.sub(r"\s+", " ", title[1]).strip()[:200] if title else "",
            "mentions": len(re.findall(r"terraform|opentofu", text, re.I)), "text": text[:20000]}


def registry_facts(namespace, name):
    status, _, body = fetch_page(f"https://registry.terraform.io/v1/providers/{namespace}/{name}")
    terraform = json.loads(body) if status == 200 else {}
    if status not in (200, 404):
        raise Unavailable(f"the Terraform Registry answered {status}")
    status, _, body = fetch_page(
        f"https://api.opentofu.org/registry/docs/providers/{namespace.lower()}/{name}/index.json")
    versions = json.loads(body).get("versions", []) if status == 200 else []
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

    def __init__(self, store):
        self.store = store

    def __call__(self, entry):
        slug = github_slug(entry.url)
        return self.repository(entry, slug) if slug else self.page(entry)

    def repository(self, entry, slug):
        item = self.store.evidence(f"repo:{slug}", lambda: repository_facts(slug))
        facts, seen = item["value"], item["checked"]
        home = f"https://github.com/{slug}"
        if facts["state"] == "gone":
            gone = check(CONCERN, "The repository was not found.", INSPECTED, [source(home, seen)])
            return {"maintenance": gone, "usability": gone}
        if facts["state"] != "ok":
            missing = check(UNKNOWN, "The repository could not be read. That says nothing about the project.")
            return {"maintenance": missing, "usability": missing}
        latest = facts["releases"][0] if facts["releases"] else None
        note = f"last push {facts['pushed'][:10]}, {facts['stars']} stars"
        state = "; ".join([f"latest release {latest['tag']}" if latest else "no releases",
                           f"{facts['tests']} test files", f"license {facts['license'] or 'not detected'}"])
        if facts["name"].lower() != slug.lower():
            maintenance = check(CONCERN, f"The repository moved to {facts['name']}.", INSPECTED,
                                [source(f"https://github.com/{facts['name']}", seen, note)])
        elif facts["archived"]:
            maintenance = check(CONCERN, "The repository is archived.", INSPECTED, [source(home, seen, note)])
        else:
            maintenance = check(VERIFIED, f"Not archived or moved; {state}.", INSPECTED, [source(home, seen, note)])
        deeper = [part for part in urlsplit(entry.url).path.split("/") if part][2:]
        if deeper:
            usability = check(UNKNOWN, "The entry links inside a larger repository, whose README may describe something "
                              "else. Open the linked path.", INSPECTED, [source(entry.url, seen)])
        else:
            usability = self.usability(slug, facts, seen)
        result = {"maintenance": maintenance, "usability": usability}
        mentions = len(re.findall(r"terraform|opentofu", facts["readme"], re.I))
        result["purpose"] = check(
            UNKNOWN, f"The README mentions Terraform or OpenTofu {mentions} time{'s' * (mentions != 1)}. "
            "No reviewer has recorded who this helps, and how.", INSPECTED, [source(home, seen)])
        if untraced := self.untraced(entry, facts):
            result["accuracy"] = check(
                UNKNOWN, "Not found in the README or documented resources, so check these words first: "
                + ", ".join(untraced[:8]) + ".", INSPECTED, [source(home, seen)])
        return result

    def usability(self, slug, facts, seen):
        readme = f"https://github.com/{slug}/blob/{facts['commit'] or 'HEAD'}/{facts['readme_path'] or ''}"
        namespace, name = slug.split("/")
        if name.startswith("terraform-provider-"):
            name = name.removeprefix("terraform-provider-")
            item = self.store.evidence(f"registry:{namespace}/{name}", lambda: registry_facts(namespace, name))
            registry = item["value"]
            places = [f"{label} {registry[key]}" for key, label in (
                ("terraform", "the Terraform Registry as"), ("opentofu", "the OpenTofu Registry as")) if registry.get(key)]
            if places:
                return check(VERIFIED, f"Published on {' and '.join(places)}, with {len(facts['resources'])} "
                             "documented resources and data sources. Not run.", INSPECTED,
                             [source(f"https://registry.terraform.io/providers/{namespace}/{name}", item["checked"])])
        install = re.search(r"^#+.*\b(?:install|getting started|quick ?start|usage|set ?up|try it)", facts["readme"], re.M | re.I)
        example = "```" in facts["readme"]
        if install and example:
            return check(VERIFIED, "The README documents how to get it and shows an example. Not run.", INSPECTED,
                         [source(readme, seen)])
        lacking = " or ".join(name for name, found in (("install steps", install), ("an example", example)) if not found)
        return check(UNKNOWN, f"The README does not obviously show {lacking}.", INSPECTED, [source(readme, seen)])

    @staticmethod
    def untraced(entry, facts):
        known = set(words(facts["readme"])) | set(words(" ".join(facts["resources"]).replace("_", " ").replace("-", " ")))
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
        if facts["state"] == "gone":
            gone = check(CONCERN, f"The page answered {facts['status']}.", INSPECTED, evidence)
            return {"maintenance": gone, "usability": gone}
        if facts["state"] != "ok":
            missing = check(UNKNOWN, "The page could not be read. That says nothing about the project.")
            return {"maintenance": missing, "usability": missing}

        def host(url):
            return urlsplit(url).netloc.lower().removeprefix("www.")
        moved = host(facts["final"]) != host(entry.url)
        maintenance = check(CONCERN, f"The page redirects to {host(facts['final'])}.", INSPECTED, evidence) if moved \
            else check(UNKNOWN, "The page responds. Whether it is maintained was not checked.", INSPECTED, evidence)
        usability = check(UNKNOWN, f"The page's own text mentions Terraform or OpenTofu {facts['mentions']} times. "
                          "Try it to confirm that it works." if facts["mentions"] else
                          "The page's own text never mentions Terraform. It may need a browser.", INSPECTED, evidence)
        return {"maintenance": maintenance, "usability": usability}


class Mirror:
    """A bare clone in the data directory, so the maintainer's checkout is never touched."""

    def __init__(self, root, repository):
        self.path, self.remote = Path(root) / "repo.git", f"https://github.com/{repository}.git"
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

    def has(self, commit):
        return self.git("cat-file", "-e", f"{commit}^{{commit}}", ok=(0, 1, 128))[0] == 0

    def show(self, revision, path="README.md"):
        return self.git("show", f"{revision}:{path}")[1]

    def merge(self, base, head):
        """Return (before, after, conflict) revisions. A conflict yields the proposal, not a fake merge."""
        code, output = self.git("merge-tree", "--write-tree", base, head, ok=(0, 1))
        if code == 0:
            return base, output.split()[0], False
        return self.git("merge-base", base, head)[1].strip(), head, True

    def other_files(self, before, after):
        return self.git("diff", before, after, "--", ".", ":!README.md")[1]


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
        failures, review = check_new_links.check_urls(due, self.config)
        for url in due:
            failure = next((item for item in failures if item.startswith(f"{url}: ")), None)
            self.store.keep(f"link:{url}", {"state": "failed", "why": failure.removeprefix(f"{url}: ")} if failure
                            else {"state": "review"} if url in review else {"state": "ok"})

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
        extra = ["-F", f"after={after}"] if after else []
        page = api("graphql", "-f", f"query={PULLS}", "-F", f"owner={owner}", "-F", f"name={name}", *extra)
        page = page["data"]["repository"]["pullRequests"]
        pulls += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return {str(pull["number"]): pull for pull in pulls}
        after = page["pageInfo"]["endCursor"]


def workflow_runs(repository, pulls, store):
    """Return the latest state of each workflow for each open head."""
    heads = {pull["headRefOid"]: number for number, pull in pulls.items()}
    since = min((pull["createdAt"][:10] for pull in pulls.values()), default=str(now().date()))
    latest, page = {}, 1
    while True:
        batch = api(f"repos/{repository}/actions/runs?event=pull_request&created=%3E%3D{since}&per_page=100&page={page}")
        for run in batch["workflow_runs"]:
            number = heads.get(run["head_sha"])
            key = (number, run["name"])
            # Two events for one commit cancel each other, so a cancelled run never hides a finished one.
            if number and (key not in latest or recency(run) > recency(latest[key])):
                latest[key] = run
        page += 1
        if len(batch["workflow_runs"]) < 100 or page > 10:
            break
    states = {number: {} for number in pulls}
    for (number, name), run in latest.items():
        states[number][name] = describe_run(run, repository, store)
    return states


def recency(run):
    return run["conclusion"] != "cancelled", run["created_at"]


def describe_run(run, repository, store):
    state = {"url": run["html_url"], "created": run["created_at"], "state": run["conclusion"] or run["status"]}
    if state["state"] == "action_required":
        state |= {"state": "approval", "deadline": (when(run["created_at"]) + APPROVAL_WINDOW).isoformat()}
    elif state["state"] == "failure":
        jobs = store.evidence(f"jobs:{run['id']}", lambda: {
            "state": "ok", "count": api(f"repos/{repository}/actions/runs/{run['id']}/jobs")["total_count"]})
        if jobs["value"].get("count") == 0:
            # Nothing ran. GitHub ends runs that wait 30 days, and runs whose pull request closes.
            waited = when(run["updated_at"]) - when(run["created_at"])
            state["state"] = "expired" if waited >= APPROVAL_WINDOW - timedelta(days=1) else "cancelled"
    return state


def hosted(states):
    """Reduce a pull request's workflows to the state that needs attention first."""
    order = ("failure", "approval", "expired", "cancelled", "in_progress", "queued", "success")
    kinds = {state["state"] for state in states.values()}
    overall = next((kind for kind in order if kind in kinds), "none" if not kinds else sorted(kinds)[0])
    deadlines = [state["deadline"] for state in states.values() if "deadline" in state]
    return {"state": overall, "deadline": min(deadlines, default=None), "workflows": states}


def human_review(pull):
    """Return the latest verdict by someone other than the author, and whether it covers the head."""
    author = (pull["author"] or {}).get("login")
    verdicts = [review for review in pull["reviews"]["nodes"]
                if review["state"] in ("APPROVED", "CHANGES_REQUESTED")
                and (review["author"] or {}).get("login") not in (None, author)]
    if not verdicts:
        return {"state": "none"}
    last = verdicts[-1]
    return {"state": last["state"].lower(), "by": last["author"]["login"], "date": last["submittedAt"][:10],
            "current": (last["commit"] or {}).get("oid") == pull["headRefOid"]}


def statuses(record):
    return digest([[item["name"], {name: item["inspected"][name]["status"] for name in sorted(item["inspected"])}]
                   for item in record["items"]])


def pin(record, records, decision):
    """Name the exact submission and evidence that a decision was made on."""
    rivals = {str(number): records[str(number)]["revision"]["head"]
              for number in decision.get("compared", []) if str(number) in records}
    return {"head": record["revision"]["head"], "metadata": record["metadata"], "checklist": CHECKLIST,
            "statuses": statuses(record), "rivals": rivals, "date": str(now().date())}


def stale_reasons(record, records, reviewed):
    reasons = []
    if reviewed["head"] != record["revision"]["head"]:
        reasons.append("the branch changed")
    if reviewed["metadata"] != record["metadata"]:
        reasons.append("the title or description changed")
    if reviewed["checklist"] != CHECKLIST:
        reasons.append("the checklist changed")
    if reviewed["statuses"] != statuses(record):
        reasons.append("the evidence about the project changed")
    for number, head in reviewed["rivals"].items():
        if number not in records:
            reasons.append(f"#{number}, which it was compared with, is no longer open")
        elif records[number]["revision"]["head"] != head:
            reasons.append(f"#{number}, which it was compared with, changed")
    return reasons


def default_queue(record):
    """Place a pull request nobody has decided on. Only maintenance can skip a project review."""
    if record["human"]["state"] == "approved" and record["human"]["current"]:
        return "final"
    if not record["items"]:
        return "close" if record["merge"] == "clean" else "incomplete"
    routine = all(item["change"] == "files" and all(result["status"] != CONCERN for result in item["checks"].values())
                  for item in record["items"])
    return "final" if routine and record["hosted"]["state"] == "success" else "incomplete"


def apply_decision(record, records, decision):
    """Lay a recorded human judgment over the facts, and flag it when the facts moved."""
    record["decision"], record["reconsider"] = decision, []
    record["queue"] = default_queue(record)
    if not decision:
        return
    record["reconsider"] = stale_reasons(record, records, decision["reviewed"])
    changed = decision["reviewed"]["head"] != record["revision"]["head"]
    record["queue"] = "incomplete" if changed else decision["queue"]
    record["next"] = {"by": record["next"]["by"], "action": "Review the new commits, then record a new decision."} \
        if changed else {"by": decision.get("by", "maintainer"), "action": decision["action"]}
    if changed:
        return
    for item in record["items"]:
        answers = {**decision.get("checks", {}), **decision.get("entries", {}).get(item["name"], {}).get("checks", {})}
        for name, answer in answers.items():
            if name in item["checks"]:
                item["checks"][name] = {"evidence": [], "basis": INSPECTED, **answer}


def invalid_decision(decision):
    needed = {"changes": ("draft",), "judgment": ("question", "for", "against"), "close": ("reopen",),
              "incomplete": ("missing", "who"), "candidate": ("for",)}
    if decision.get("queue") not in QUEUES:
        return f"queue must be one of {', '.join(QUEUES)}"
    lacking = [name for name in ("action", *needed.get(decision["queue"], ())) if not decision.get(name)]
    return f"missing {', '.join(lacking)}" if lacking else None


class Review:
    def __init__(self, arguments):
        self.repository = arguments.repository
        self.store = Store(arguments.data, arguments.offline, arguments.refresh)
        self.mirror = Mirror(arguments.data, arguments.repository)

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
        moved = [number for number, pull in pulls.items()
                 if self.mirror.git("rev-parse", f"refs/pull/{number}")[1].strip() != pull["headRefOid"]]
        if moved:
            fresh = open_pulls(self.repository)
            pulls = {number: fresh.get(number, pull) for number, pull in pulls.items()}
        snapshot = {"read": now().isoformat(), "repository": self.repository, "pulls": pulls,
                    "base": self.mirror.git("rev-parse", f"refs/heads/{BRANCH}")[1].strip(),
                    "runs": workflow_runs(self.repository, pulls, self.store)}
        self.store.write("snapshot.json", snapshot)
        return before, snapshot

    def proposals(self, snapshot):
        """Return the before and after README of every pull request, and the entries each one adds."""
        result = {}
        base = snapshot["base"]
        for number, pull in snapshot["pulls"].items():
            if not self.mirror.has(pull["headRefOid"]):
                result[number] = None
                continue
            before, after, conflict = self.mirror.merge(base, pull["headRefOid"])
            old, new = self.mirror.show(before), self.mirror.show(after)
            entries = [change.entry for change in compare(parse(old), parse(new)) if change.kind != "removed"]
            result[number] = {"before": old, "after": new, "conflict": conflict, "merge": after, "entries": entries,
                              "diff": self.mirror.other_files(before, after)}
        return result

    def run(self, wanted=None):
        """Review the wanted pull requests, or all of them, against master and each other."""
        previous, snapshot = self.refresh()
        proposals = self.proposals(snapshot)
        wanted = [str(number) for number in wanted or proposals]
        if unknown := [number for number in wanted if number not in proposals]:
            sys.exit(f"Not an open pull request: {', '.join(unknown)}")
        readable = [number for number in wanted if proposals[number]]
        links = Links(self.store, self.mirror, snapshot["base"])
        for number in readable:
            scans = [links.read(proposals[number][side]) for side in ("before", "after")]
            proposals[number]["urls"] = set(scans[1]["urls"]) - set(scans[0]["urls"]) if all(scans) else set()
        links.check(set().union(*(proposals[number]["urls"] for number in readable)))
        inspector = Inspector(self.store)
        with ThreadPoolExecutor(6) as pool:  # Fill the cache in parallel; records are built from it below.
            list(pool.map(inspector, [entry for number in readable for entry in proposals[number]["entries"]]))
        old_records = self.store.read("records.json", {})
        records = {number: record for number, record in old_records.items() if number in proposals}
        for number in wanted:
            records[number] = self.record(number, snapshot, proposals, links, inspector)
        links.directory.cleanup()
        decisions = self.store.read("decisions.json", {})
        for number, decision in decisions.items():
            if number in records and "reviewed" not in decision:
                if problem := invalid_decision(decision):
                    sys.exit(f"decisions.json: #{number}: {problem}")
                # The reviewer read the last report, so a push since then must show up as a change.
                seen = old_records if number in old_records else records
                decision["reviewed"] = pin(seen[number], seen, decision)
        self.store.write("decisions.json", decisions)
        for number, record in records.items():
            for item in record["items"]:
                item["checks"] = json.loads(json.dumps(item["inspected"]))
            apply_decision(record, records, decisions.get(number))
            record["changed"] = self.changed(old_records.get(number), record)
        self.store.write("records.json", records)
        news = {"added": sorted(set(snapshot["pulls"]) - set(previous["pulls"]), key=int),
                "closed": sorted(set(previous["pulls"]) - set(snapshot["pulls"]), key=int)}
        self.store.write("report/reviews.json", {"read": snapshot["read"], "base": snapshot["base"],
                                                 "checklist": CHECKLIST, "news": news, "records": records})
        review_report.write(self.store.root / "report", snapshot, records, news)
        return records

    def record(self, number, snapshot, proposals, links, inspector):
        pull, proposal = snapshot["pulls"][number], proposals[number]
        author = pull["author"] or {"login": "ghost", "__typename": "User"}
        submission = {"number": pull["number"], "title": pull["title"], "url": pull["url"], "body": pull["body"],
                      "author": author["login"], "bot": author["__typename"] == "Bot", "draft": pull["isDraft"],
                      "base": snapshot["base"], "head": pull["headRefOid"]}
        rivals = [{"name": entry.name, "url": entry.url, "text": entry.text, "section": entry.section, "where": f"#{other}"}
                  for other, item in proposals.items() if item and other != number for entry in item["entries"]]
        if proposal:
            submission["merge"] = None if proposal["conflict"] else proposal["merge"]
            record = assess(submission, proposal["before"], proposal["after"], proposal["diff"],
                            conflict=proposal["conflict"], rivals=rivals,
                            links=links.result(proposal["before"], proposal["after"]), inspect=inspector)
        else:
            record = assess(submission, "", "", rivals=rivals)
            record |= {"merge": "unknown", "gaps": ["The commits were not available, so nothing was reviewed."],
                       "next": {"by": "maintainer", "action": "Run the review again. The commits could not be read."}}
        for item in record["items"]:
            item["inspected"] = item["checks"]
        record["metadata"] = digest(pull["title"], pull["body"], pull["isDraft"])
        record["hosted"] = hosted(snapshot["runs"].get(number, {}))
        record["human"] = human_review(pull)
        record["created"] = pull["createdAt"]
        if found := problems(record):
            record["gaps"] += [f"The record is malformed: {problem}" for problem in found]
        return record

    @staticmethod
    def changed(old, new):
        """Name the inputs that differ from the last run, so a quiet run can be seen to be quiet."""
        if not old:
            return ["new"]
        parts = {
            "base": lambda record: record["revision"]["base"], "branch": lambda record: record["revision"]["head"],
            "description": lambda record: record["metadata"], "checklist": lambda record: record["checklist"],
            "evidence": lambda record: [statuses(record), record["links"]],
            "similar submissions": lambda record: [(item["closest"] or {}).get("pulls") for item in record["items"]],
            "workflows": lambda record: record["hosted"], "review": lambda record: record["human"],
            "decision": lambda record: record["decision"],
        }
        return [name for name, part in parts.items() if part(old) != part(new)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("numbers", nargs="*", type=int, help="pull requests to review")
    parser.add_argument("--all", action="store_true", help="review every open pull request")
    parser.add_argument("--offline", action="store_true", help="use only saved data")
    parser.add_argument("--refresh", action="store_true", help="read all evidence again")
    parser.add_argument("--decide", choices=QUEUES, help="record a decision for one pull request")
    parser.add_argument("--action", help="next action to record with --decide")
    parser.add_argument("--set", action="append", default=[], metavar="FIELD=TEXT",
                        help="another decision field, such as for, against, question, draft or reopen")
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--data", default=os.environ.get("AWESOME_TF_REVIEWS",
                                                         Path.home() / ".local/share/awesome-tf-reviews"))
    arguments = parser.parse_args()
    if arguments.all == bool(arguments.numbers):
        parser.error("name pull requests, or use --all")
    review = Review(arguments)
    if arguments.decide:
        if len(arguments.numbers) != 1:
            parser.error("--decide needs exactly one pull request")
        decision = {"queue": arguments.decide, "action": arguments.action,
                    **dict(item.split("=", 1) for item in arguments.set)}
        if problem := invalid_decision(decision):
            parser.error(problem)
        decisions = review.store.read("decisions.json", {})
        decisions[str(arguments.numbers[0])] = decision
        review.store.write("decisions.json", decisions)
    records = review.run(arguments.numbers)
    for number in arguments.numbers:
        print(review_report.details(records[str(number)]))
    store = review.store
    print(f"{len(records)} open pull requests. Evidence: {len(store.fetched)} read, "
          f"{len(store.reused - store.fetched)} reused. "
          f"Changed since the last run: {sum(bool(record['changed']) for record in records.values())}.",
          file=sys.stderr)
    print(f"Report: {store.root / 'report' / 'index.md'}", file=sys.stderr)


if __name__ == "__main__":
    main()
