"""Recorded decisions: the editorial outcome, what it was based on, and what still blocks it.

A decision is a person's judgment, so a run never rewrites one. It compares what the decision was
based on with what is true now, names what differs, and works out what has to happen next.
"""

from datetime import date, datetime, timedelta

from review_entries import identity
from review_model import ANSWERED, CHECKLIST, CONCERN, INSPECTED, UNKNOWN, digest

FORMAT = 2  # shape of a decision and of its pin; older ones are converted when they are read
OVERLAP = 0.4  # similarity from which a newer submission is worth a second look
INACTIVE = timedelta(days=60)
ADOPTED = date(2026, 12, 25)  # requests made before the inactivity convention count from here

OUTCOMES = {
    "accept": "Accept",
    "edits": "Accept with edits",
    "changes": "Request changes",
    "maintainer": "Needs maintainer decision",
    "decline": "Decline",
    "defer": "Defer",
}
UNDECIDED = "Not reviewed"

# What has to happen before a decision can be carried out. The first match is shown first.
READINESS = {
    "review": "Needs a first review",
    "draft": "Still a draft",
    "reevaluate": "Needs re-evaluation",
    "author": "Waiting for author",
    "independent": "Waiting for independent review",
    "judgment": "Needs maintainer judgment",
    "held": "On hold",
    "edits": "Edits to apply",
    "conflict": "Needs conflict resolution",
    "approval": "Waiting for workflow approval",
    "ci": "Waiting for CI",
    "ready": "Ready to merge",
    "close": "Ready to close",
}

NEEDED = {"changes": ("draft",), "maintainer": ("question",), "decline": ("change",), "defer": ("change",)}
OLD_QUEUES = {"final": "accept", "candidate": "accept", "changes": "changes", "judgment": "maintainer",
              "close": "decline", "incomplete": "defer"}


def upgrade(decision):
    """Convert a decision from the first format. Its judgment is kept, but it has to be confirmed."""
    if "outcome" in decision:
        return decision
    old = dict(decision)
    outcome = OLD_QUEUES.get(old.pop("queue", None), "defer")
    if outcome == "accept" and old.get("suggested"):
        outcome = "edits"
    change = old.pop("reopen", None) or old.pop("missing", None)
    who = old.pop("who", None)
    return {"recommendation": old.get("action", ""), "against": (old.get("concerns") or [""])[0],
            **old, **({"change": change} if change else {}), **({"by": who} if who else {}), "outcome": outcome}


def invalid(decision, record=None):
    """Explain why a decision cannot be recorded, or return None."""
    outcome = decision.get("outcome")
    if outcome not in OUTCOMES:
        return f"outcome must be one of {', '.join(OUTCOMES)}"
    projects = [item for item in record["items"] if item["url"]] if record else None
    needed = ["recommendation", "action", *NEEDED.get(outcome, ())]
    if projects is None or projects:
        needed += ["for", "against"]
    if lacking := [name for name in needed if not decision.get(name)]:
        return f"missing {', '.join(lacking)}"
    if any(not str(number).isdigit() for number in decision.get("compared", [])):
        return "compared must be a list of pull request numbers"
    entries = decision.get("entries", {})
    if wrong := [name for name, entry in entries.items() if entry.get("outcome", outcome) not in OUTCOMES]:
        return f"unknown outcome for {', '.join(wrong)}"
    if outcome in ("accept", "edits"):
        # One pull request merges all of its entries, so each needs its own judgment.
        added = [item["name"] for item in projects or [] if item["change"] == "added"]
        if len(set(added)) < len(added):
            return "two entries have the same name, so ask for names that tell them apart"
        if len(added) > 1 and (missing := [name for name in added if not entries.get(name, {}).get("outcome")]):
            return f"no separate outcome for {', '.join(missing)}"
        allowed = ("accept",) if outcome == "accept" else ("accept", "edits")
        if worse := [name for name, entry in entries.items() if entry.get("outcome", outcome) not in allowed]:
            return f"{', '.join(worse)} cannot be merged, so the pull request cannot either"
        for item in projects or []:
            answers = answers_for(item, record, decision)
            # A script may confirm something, but what it doubts or does not know needs a person.
            if item["change"] == "added" and (open_ := [name for name in ANSWERED if answers.get(
                    name, {"status": item["inspected"][name]["status"].replace(CONCERN, UNKNOWN)})["status"] == UNKNOWN]):
                return f"{item['name']} is accepted, but nobody has answered: {', '.join(open_)}"
    return None


def answers_for(item, record, decision):
    """Return the recorded answers for one item. What was found about one project says nothing about another."""
    shared = decision.get("checks", {})
    if sum(other["change"] == "added" for other in record["items"]) > 1:
        shared = {name: answer for name, answer in shared.items() if name == "disclosure"}
    return {**shared, **decision.get("entries", {}).get(item["name"], {}).get("checks", {})}


def key_of(url):
    """Return a stable key for a project address."""
    host, path, query = identity(url)
    return f"{host}{path}{'?' + query if query else ''}"


def item_key(item):
    return f"{item['name']} {item['url']}"


def proposal(record):
    """Return what the pull request adds or changes, without line numbers or its place in history."""
    return {item_key(item): {"name": item["name"], "digest": item["digest"], "address": item["url"] and key_of(item["url"])}
            for item in record["items"]}


def compared(decision):
    """Return the pull requests a decision was weighed against."""
    named = [item.get("where", "") for item in decision.get("alternatives", [])]
    return sorted({str(number) for number in decision.get("compared", [])}
                  | {where.split()[0].strip("#,") for where in named if where.startswith("#")}, key=int)


def listing(entries):
    """Index the entries on master, so that a change to one of them can be noticed. Formatting does not count."""
    return {key_of(entry.url): digest(entry.text.lstrip("-*+ \t").split(), entry.section) for entry in entries}


def pin(record, records, decision, listed):
    """Keep what a decision was based on: the submission, the evidence and what it was compared with."""
    near = [other for item in record["items"] for other in ((item["closest"] or {}).get("master") or [])[:2]]
    known = [key_of(item["url"]) for item in decision.get("alternatives") or near if item.get("url")]
    return {
        # What the author said after the report was read has not been considered.
        "format": FORMAT, "at": record["read"], "date": record["read"][:10],
        "head": record["revision"]["head"], "base": record["revision"]["base"],
        "metadata": record["metadata"], "checklist": CHECKLIST, "proposal": proposal(record),
        "evidence": {item_key(item): item["basis"] for item in record["items"]},
        "compared": {number: proposal(records[number]) for number in compared(decision) if number in records},
        "listed": {key: listed[key] for key in known if key in listed},
        "open": {number: digest(proposal(other)) for number, other in records.items() if other["merge"] != "unknown"},
    }


def plain(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    return ", ".join(map(str, value)) or "none" if isinstance(value, list) else str(value or "none")


def moved(old, new):
    """Say how two sets of facts differ. A fact that could not be read this time is not a change."""
    return [f"{name}: {plain(old[name])} → {plain(new[name])}" for name in sorted(old.keys() & new.keys())
            if old[name] != new[name]]


def reconsider(record, records, decision, listed, earlier):
    """Return why a decision needs another look, and the checks whose recorded answers no longer apply.

    listed indexes master now. earlier indexes master when the decision was made, or is None.
    """
    was, reasons, affected = decision["reviewed"], [], {}
    if was.get("format") != FORMAT:
        return ["it was recorded before the evidence behind it was kept"], affected
    if record["merge"] == "unknown":
        return ["the commits could not be read"], affected
    now = proposal(record)
    for key in was["proposal"].keys() | now.keys():
        before, after = was["proposal"].get(key), now.get(key)
        if before != after:
            name = (after or before)["name"]
            affected[key] = None  # every answer about this entry
            reasons.append(f"{name} was added to it" if not before else f"{name} was removed from it" if not after
                           else f"the proposed text or files for {name} changed")
    reasons.sort()
    if was["metadata"] != record["metadata"]:
        reasons.append("the title or description changed")
    if was["checklist"] != CHECKLIST:
        reasons.append("the checklist changed")
    for item in record["items"]:
        key = item_key(item)
        if key in affected:
            continue  # the entry itself changed, which already reopens all of it
        for name, facts in item["basis"].items():
            if not (found := moved(was["evidence"].get(key, {}).get(name, {}), facts)):
                continue
            affected.setdefault(key, set()).add(name)
            reasons.append(f"new evidence about {name} of {item['name']} ({'; '.join(found)})")
    if (record.get("reopened") or "") > was["at"]:
        reasons.append("it was reopened")
    if (record.get("replied") or "") > was["at"]:
        reasons.append("the author replied")
    for number, before in was["compared"].items():
        if number not in records:
            merged = any(entry["address"] in listed for entry in before.values())
            outcome = "is on the list now" if merged else "was closed"
            reasons.append(f"#{number}, which it was compared with, {outcome}")
        elif records[number]["merge"] != "unknown" and proposal(records[number]) != before:
            reasons.append(f"#{number}, which it was compared with, changed")
    for key, before in was["listed"].items():
        if listed.get(key) != before:
            reasons.append(f"the listed entry for {key} {'changed' if key in listed else 'was removed'}")
    reasons += overlaps(record, records, was, earlier)
    if (due := decision.get("revisit")) and due <= str(datetime.fromisoformat(record["read"]).date()):
        reasons.append(f"its revisit date, {due}, has come")
    return reasons, affected


def alike(other):
    """Tell whether two entries share a subject. Sharing only a small section, such as Books, is not enough."""
    return other["score"] >= OVERLAP and sum(not word.startswith("in ") for word in other["shared"]) >= 2


def overlaps(record, records, was, earlier):
    """Name similar projects that are new, or that said something else when the decision was made."""
    known = {entry["address"] for pull in was["compared"].values() for entry in pull.values()}
    found = []
    for item in record["items"]:
        closest = item["closest"] or {}
        for other in closest.get("pulls") or []:
            number = other["where"].strip("#")
            if not alike(other) or number in was["compared"] or records[number]["merge"] == "unknown":
                continue
            if number not in was["open"]:
                found.append(f"a similar project, {other['name']}, was submitted in #{number}")
            elif was["open"][number] != digest(proposal(records[number])):
                found.append(f"#{number}, which adds the similar project {other['name']}, changed")
        for other in closest.get("master") or []:
            key = key_of(other["url"])
            if alike(other) and earlier is not None and key not in earlier and key not in known:
                found.append(f"a similar project, {other['name']}, was added to the list")
    return list(dict.fromkeys(found))


def blockers(record):
    """Return everything that stands between a decision and carrying it out, most urgent first."""
    decision = record["decision"]
    if not decision:
        return ["review"]
    outcome, hosted = decision["outcome"], record["hosted"]["state"]
    found = {"reevaluate": bool(record["reconsider"]), "author": outcome == "changes",
             "independent": bool(decision.get("independent")), "judgment": outcome == "maintainer",
             "held": outcome == "defer" or bool(decision.get("hold")), "edits": outcome == "edits"}
    if outcome in ("accept", "edits"):
        found["draft"] = record["draft"]
        found["independent"] |= bool(record["human"]["objections"])
    if outcome != "decline":
        found |= {"conflict": record["merge"] == "conflict", "approval": hosted == "approval",
                  "ci": hosted not in ("success", "approval") and record["merge"] != "conflict"}
    return [name for name in READINESS if found.get(name)] or ["close" if outcome == "decline" else "ready"]


def apply(record, records, decision, listed, earlier=None):
    """Lay a recorded decision over the facts. Answers whose evidence moved are shown as earlier ones."""
    record["decision"], record["reconsider"], affected = decision, [], {}
    if decision:
        record["reconsider"], affected = reconsider(record, records, decision, listed, earlier)
        old = decision["reviewed"].get("format") != FORMAT
        for item in record["items"]:
            changed = affected.get(item_key(item), ()) if not old else None
            for name, answer in answers_for(item, record, decision).items():
                if name not in item["checks"]:
                    continue
                answer = {"evidence": [], "basis": INSPECTED, **answer}
                if changed is None or name in changed:
                    item["checks"][name] = {**item["checks"][name], "earlier": answer}
                else:
                    item["checks"][name] = answer
        record["next"] = {"by": "maintainer", "action": "Look again, then confirm or change the decision: "
                          + "; ".join(record["reconsider"]) + "."} if record["reconsider"] else \
            {"by": decision.get("by", "maintainer"), "action": decision["action"]}
    record["outcome"] = decision["outcome"] if decision else None
    record["blockers"] = blockers(record)


def uncertain(record):
    """Return the open questions: the reviewer's own words, and the checks nobody has answered."""
    said = (record["decision"] or {}).get("uncertain")
    unknown = sorted({name for item in record["items"] for name, result in item["checks"].items()
                      if result["status"] == UNKNOWN})
    return [said] * bool(said) + [f"Not checked: {', '.join(unknown)}."] * bool(unknown)


def inactive_from(record):
    """Return the day from which an unanswered request may close the pull request."""
    if record["outcome"] != "changes" or not record.get("asked") or "reevaluate" in record["blockers"]:
        return None
    return max(datetime.fromisoformat(record["asked"].replace("Z", "+00:00")).date(), ADOPTED) + INACTIVE
