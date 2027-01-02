"""Render review records as Markdown and as a local HTML page. All submitted text is escaped."""

import base64
from datetime import datetime
import hashlib
import html
import re
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from review_decisions import OUTCOMES, READINESS, UNDECIDED, inactive_from, uncertain
from review_model import LENSES, QUESTIONS, UNKNOWN, escape_markdown, tasks

NEW_YORK = ZoneInfo("America/New_York")
KINDS = {"provider": "Providers", "module": "Modules and examples", "tool": "Tools", "platform": "Platforms",
         "learning": "Learning", "maintenance": "Repository maintenance"}
# What a maintainer can do now comes first, and what waits for someone else last.
QUEUES = {
    "Ready to merge": ("ready",), "Recommended decline": ("close",), "Needs editorial edits": ("edits",),
    "Needs maintainer judgment": ("judgment",), "Needs re-evaluation": ("reevaluate",), "Needs a first review": ("review",),
    "Technically blocked": ("conflict", "approval", "ci"), "Waiting for independent review": ("independent",),
    "On hold": ("held",), "Waiting for author": ("author", "draft")}
WAITING = ("Waiting for independent review", "On hold", "Waiting for author")
HOSTED = {"success": "green", "failure": "failed", "approval": "needs approval", "expired": "expired, never ran",
          "cancelled": "cancelled, never ran", "none": "no run found"}


def local_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(NEW_YORK).strftime("%b %-d, %-I:%M %p")


def safe_url(url):
    """Return an https URL that cannot end a Markdown link or an HTML attribute, or nothing."""
    if not url or urlsplit(url).scheme != "https" or not urlsplit(url).netloc:
        return ""
    return quote(url, safe=":/?#@!$&*+,;=%~-._")


def link(text, url):
    address = safe_url(url)
    return f"[{escape_markdown(text)}]({address})" if address else escape_markdown(text)


def fenced(text):
    """Return text as an inert block that can be copied exactly, whatever backticks it contains."""
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return [f"{fence}text", *text.splitlines(), fence, ""]


def note(record):
    return record["decision"] or {}


FIELDS = (("Strongest reason to include it", "for"), ("Strongest reason against", "against"),
          ("Question to settle", "question"), ("What would change this", "change"), ("On hold because", "hold"),
          ("Needs someone independent because", "independent"), ("Look again on", "revisit"))


def group(record):
    if task := note(record).get("task"):
        return task
    if not projects(record):
        return KINDS["maintenance"]
    item = projects(record)[0]
    found = tasks(item["text"])
    if item["kind"] == "provider":
        return f"Providers: {found[0].lower()}" if found else KINDS["provider"]
    return found[0] if found else KINDS[item["kind"]]


def described(record):
    """Return what was proposed: a reviewer's sentence, or the submitted text marked as such."""
    if summary := note(record).get("summary"):
        return summary
    texts = [item["text"].split("](", 1)[-1].partition(")")[2].lstrip(" -–—") if item["change"] != "files"
             else f"Changes {item['text']}" for item in record["items"]]
    return "Submitted as: " + " / ".join(texts) if texts else "Merging this changes nothing."


def neighbours(record):
    """Return (name, url, where, difference) for the closest alternatives, reviewer's choice first."""
    if chosen := note(record).get("alternatives"):
        return [(item["name"], item["url"], item.get("where", ""), item["difference"]) for item in chosen]
    found = []
    for item in record["items"]:
        for other in ((item["closest"] or {}).get("master") or [])[:2] + ((item["closest"] or {}).get("pulls") or [])[:2]:
            found.append((other["name"], other["url"], other["where"], "similar wording, not compared"))
    return found


def concerns(record):
    listed = list(note(record).get("concerns", []))
    if not record["decision"]:
        listed += [f"{finding['rule']}: {finding['message']}" for finding in record["findings"]]
    if record["links"] and record["links"]["failures"]:
        listed += [f"Link check: {failure}" for failure in record["links"]["failures"]]
    return listed


def outcome(record):
    return OUTCOMES.get(record["outcome"], UNDECIDED)


def readiness(record):
    """Say what stands in the way, most urgent first."""
    state = HOSTED.get(record["hosted"]["state"], record["hosted"]["state"])
    text = [READINESS[name] + (f" ({state})" if name == "ci" else "") for name in record["blockers"]]
    if day := inactive_from(record):
        text.append(f"no answer since the last request; may be closed from {day:%b %-d}")
    return "; ".join(text)


def recommendation(record):
    if note(record):
        return note(record)["recommendation"]
    return f"{UNDECIDED}. {record['next']['action']}"


def facts(record):
    links = record["links"]
    human = record["human"]
    return {
        "hosted": HOSTED.get(record["hosted"]["state"], record["hosted"]["state"]),
        "local": "not run" if not links else links["status"],
        "merge": record["merge"],
        "human": human["state"].replace("_", " ") + ("" if human["state"] == "none" or human["current"] else ", older commit"),
    }


def projects(record):
    return [item for item in record["items"] if item["url"]]


def by_question(item):
    """Yield (question, name, result) in the order a reviewer thinks. Repository changes have no questions."""
    order = {name: question for question, names in QUESTIONS.items() for name in names}
    if item["change"] == "files":
        return [("", name, result) for name, result in item["checks"].items()]
    return [(order[name], name, item["checks"][name]) for name in order]


def arranged(records):
    """Return each queue with its records. Similar submissions sit next to each other."""
    ordered = sorted(records.values(), key=lambda record: (group(record), record["number"]))
    return {title: found for title, states in QUEUES.items()
            if (found := [record for record in ordered if record["blockers"][0] in states])}


def news_of(record):
    """Say what differs from the last run. The list itself moves with every merge, so that is left out."""
    return [name for name in record.get("changed", []) if name not in ("base", "new")]


def deadlines(records):
    # Whoever has to change something will push again, and that starts a new run anyway.
    waiting = [record for record in records.values()
               if record["hosted"]["deadline"] and record["outcome"] in (None, "accept", "edits")]
    return sorted(waiting, key=lambda record: record["hosted"]["deadline"])


def details(record):
    """Render one record in full."""
    decision, state = note(record), facts(record)
    lines = [f"# {link(f'#{record['number']}', record['url'])} {escape_markdown(record['title'])}", "",
             f"**{outcome(record)}** · {escape_markdown(readiness(record))} · {escape_markdown(group(record))}"
             + (" · draft" if record["draft"] else ""), "",
             escape_markdown(recommendation(record)), "",
             f"**Next ({escape_markdown(record['next']['by'])}):** {escape_markdown(record['next']['action'])}", ""]
    if record["reconsider"]:
        lines += ["**What changed since the decision**", "",
                  *(f"- {escape_markdown(reason)}" for reason in record["reconsider"]), ""]
    lines += [f"**What it is:** {escape_markdown(described(record))}", ""]
    if projects(record):
        lines += ["Project: " + ", ".join(link(item["name"], item["url"]) for item in projects(record)), ""]
    for title, key in FIELDS:
        if decision.get(key):
            lines += [f"**{title}:** {escape_markdown(decision[key])}", ""]
    if decision and (doubts := uncertain(record)):
        lines += [f"**Still uncertain:** {escape_markdown(' '.join(doubts))}", ""]
    if entries := {name: entry for name, entry in decision.get("entries", {}).items() if entry.get("outcome")}:
        lines += ["**Each entry**", "", *(f"- {escape_markdown(name)}: {OUTCOMES[entry['outcome']]}. "
                                          f"{escape_markdown(entry.get('recommendation', ''))}"
                                          for name, entry in entries.items()), ""]
    for title, key in (("Suggested entry", "suggested"), ("Draft reply", "draft")):
        if decision.get(key):
            lines += [f"**{title}**", "", *fenced(decision[key])]
    if listed := concerns(record):
        lines += ["**Concerns**", "", *(f"- {escape_markdown(item)}" for item in listed), ""]
    if near := neighbours(record):
        lines += ["**Closest alternatives**", "",
                  *(f"- {link(name, url)}{f' ({escape_markdown(where)})' if where else ''}: {escape_markdown(difference)}"
                    for name, url, where, difference in near), ""]
    for item in record["items"]:
        place = f", {escape_markdown(item['section'])}, line {item['line']}" if item["line"] else ""
        lines += [f"## {item['change'].capitalize()}: {escape_markdown(item['name'])}{place}", ""]
        if item.get("was") and item["was"]["text"] != item["text"]:
            lines += [f"Before: {escape_markdown(item['was']['text'])}", ""]
        lines += [f"Proposed: {escape_markdown(item['text'])}", "", *(
            f"- {kind}: {LENSES[kind]}" for kind in item.get("lenses", [])), "",
            "| Question | Check | Status | Why | Basis | Evidence |", "|---|---|---|---|---|---|"]
        asked = None
        for question, name, result in by_question(item):
            proof = ", ".join(link(entry.get("note") or urlsplit(entry["url"]).netloc, entry["url"])
                              + (f" ({entry['checked'][:10]})" if entry.get("checked") else "")
                              for entry in result["evidence"])
            reason = escape_markdown(result["reason"])
            if earlier := result.get("earlier"):
                reason += f" Answered before this changed: {earlier['status']}, {escape_markdown(earlier['reason'])}"
            lines.append(f"| {question if question != asked else ''} | {name} | {result['status']} | {reason} | "
                         f"{result['basis']} | {proof} |")
            asked = question
        lines.append("")
    if decision.get("evidence"):
        lines += ["**Evidence**", "", *(f"- {link(entry['note'], entry['url'])}, {entry.get('checked', '')}"
                                       for entry in decision["evidence"]), ""]
    lines += [f"**State:** hosted checks {state['hosted']}; local link check {state['local']}; merge {state['merge']}; "
              f"human review {state['human']}.", ""]
    if record["hosted"]["deadline"]:
        lines += [f"Workflow approval ends {local_time(record['hosted']['deadline'])} New York time.", ""]
    lines += [f"- {escape_markdown(gap)}" for gap in record["gaps"]]
    revision = record["revision"]
    lines += ["", f"Head {str(revision['head'])[:12]}, base {str(revision['base'])[:12]}, merge result "
              f"{(revision['merge'] or 'pending')[:12]}. Checklist {record['checklist']}."]
    if decision:
        lines.append(f"Decision recorded {decision['reviewed']['date']}."
                     + (f" Confirmed: {escape_markdown(decision['confirmed'])}" if decision.get("confirmed") else ""))
        lines += [f"Before that, {old['date'] or 'undated'}: {OUTCOMES[old['outcome']]}. "
                  f"{escape_markdown(old['recommendation'])}" for old in decision.get("history", [])]
    return "\n".join(lines) + "\n"


def index(snapshot, records, news):
    queues = arranged(records)
    lines = ["# Open pull requests", "",
             f"Read {local_time(snapshot['read'])} New York time against {snapshot['base'][:12]}. "
             f"{len(records)} of {len(snapshot['pulls'])} open pull requests are in this report.", "",
             "| Queue | Count |", "|---|---|", *(f"| {title} | {len(found)} |" for title, found in queues.items()), ""]

    def names(record):
        return ", ".join(link(item["name"], item["url"]) for item in projects(record)) or "repository"

    def place(record):
        return f"{link(f'#{record['number']}', record['url'])} ([details](pr/{record['number']}.md))"
    changed = [record for record in records.values() if news_of(record)]
    if news["added"] or news["closed"] or changed:
        lines += ["## Since the last run", "",
                  f"- Opened: {', '.join('#' + number for number in news['added']) or 'none'}. "
                  f"Closed: {', '.join('#' + number for number in news['closed']) or 'none'}.",
                  *(f"- {link(f'#{record['number']}', record['url'])}: {', '.join(news_of(record))}." for record in changed), ""]
    if waiting := deadlines(records):
        lines += ["## Workflow approvals ending first", "",
                  "Approving a run starts the checks. It does not accept the entry.", "",
                  "| PR | Ends, New York time | Decision |", "|---|---|---|"]
        lines += [f"| {link(f'#{record['number']}', record['url'])} | {local_time(record['hosted']['deadline'])} | "
                  f"{outcome(record)} |" for record in waiting[:8]] + [""]
    for title, found in queues.items():
        lines += [f"## {title} · {len(found)}", ""]
        if title in WAITING:
            lines += ["| PR | Project | Decision | Waiting for | Also |", "|---|---|---|---|---|"]
            lines += ["| " + " | ".join([place(record), names(record), outcome(record),
                                         escape_markdown(note(record).get("hold") or record["next"]["action"]),
                                         escape_markdown(readiness(record).partition("; ")[2]) or "nothing"]) + " |"
                      for record in found] + [""]
            continue
        lines += ["| PR | Project | Recommendation | For | Against | Closest alternatives | State | Next |",
                  "|---|---|---|---|---|---|---|---|"]
        for record in found:
            near = "<br>".join(f"{link(name, url)}: {escape_markdown(difference)}"
                               for name, url, _, difference in neighbours(record)[:2])
            lines.append("| " + " | ".join([
                place(record), names(record), f"{outcome(record)}. {escape_markdown(recommendation(record))}",
                escape_markdown(note(record).get("for") or "not assessed"),
                escape_markdown(note(record).get("against") or " ".join(concerns(record))) or "not assessed",
                near or "no match found", escape_markdown(readiness(record)),
                f"{escape_markdown(record['next']['by'])}: {escape_markdown(record['next']['action'])}"]) + " |")
        lines.append("")
    return "\n".join(lines) + "\n"


def compact(snapshot, records):
    """Summarize the backlog for a hosted job: numbers, states and fixed text only."""
    lines = ["### Open pull requests", "",
             f"{len(records)} read against {snapshot['base'][:12]}. No decisions are stored here, "
             "so this shows what needs a look, not what to accept.", "",
             "| PR | Checks | Approval ends | Merge | Links | Prompts | Unknown checks |", "|---|---|---|---|---|---|---|"]
    soonest = sorted(records.values(), key=lambda record: (record["hosted"]["deadline"] or "9", record["number"]))
    for record in soonest:
        state, ends = facts(record), record["hosted"]["deadline"]
        prompts = ", ".join(sorted({finding["rule"] for finding in record["findings"]})) or "none"
        unknown = sum(result["status"] == UNKNOWN for item in record["items"] for result in item["checks"].values())
        lines.append(f"| #{record['number']} | {state['hosted']} | {local_time(ends) if ends else ''} | {state['merge']} | "
                     f"{state['local']} | {prompts} | {unknown} |")
    return "\n".join(lines) + "\n"


STYLE = """:root{color-scheme:light dark}body{font:15px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1180px;padding:1.5rem;color:#1c2024;background:#fff}
header{position:sticky;top:0;background:#fff;padding:.75rem 0;border-bottom:1px solid #d9dde1}
input,select{font:inherit;padding:.35rem .5rem;border:1px solid #9aa3ab;border-radius:4px;background:#fff;color:inherit}
h2{margin:2rem 0 .25rem}h3{margin:1.25rem 0 .25rem;font-size:1rem}
details{border-bottom:1px solid #e4e7ea;padding:.6rem 0}summary{cursor:pointer}summary b{font-weight:600}
summary .meta{display:block;color:#59636e;font-size:.87rem;margin-left:1.1rem}
summary .meta b{color:#1c2024}
dl{display:grid;grid-template-columns:11rem 1fr;gap:.4rem 1rem;margin:.75rem 0 .5rem 1.1rem}dt{color:#59636e}dd{margin:0}
ul{margin:0;padding-left:1.1rem}.verified{color:#12683a}.concern{color:#a03a00}.unknown{color:#59636e}
blockquote{margin:0;padding-left:.75rem;border-left:3px solid #d9dde1;white-space:pre-line}
@media(max-width:700px){dl{grid-template-columns:1fr}}
@media(prefers-color-scheme:dark){body,header,input,select{background:#14171a;color:#e6e9ec}header,details{border-color:#30363d}
.verified{color:#6cc592}.concern{color:#f0a070}a{color:#8ab8ff}dt,.unknown,summary .meta{color:#a3adb7}summary .meta b{color:#e6e9ec}}"""

SCRIPT = """const rows=[...document.querySelectorAll('details')],f=document.forms[0];
function show(){const t=f.text.value.toLowerCase();let n=0;
for(const r of rows){const ok=['queue','decision','kind','merge'].every(k=>!f[k].value||r.dataset[k]===f[k].value)
&&(!t||r.textContent.toLowerCase().includes(t));r.hidden=!ok;n+=ok}
for(const s of document.querySelectorAll('section'))s.hidden=!s.querySelector('details:not([hidden])');
document.getElementById('count').textContent=n+' shown'}
f.addEventListener('input',show);f.addEventListener('submit',e=>e.preventDefault());show();"""


def page(snapshot, records):
    """Render a single self-contained page. Its policy allows only the one script below."""
    def text(value):
        return html.escape(str(value), quote=True)

    def anchor(label, url):
        address = safe_url(url)
        return f'<a href="{text(address)}" rel="noreferrer noopener">{text(label)}</a>' if address else text(label)

    def options(name, values):
        choices = "".join(f'<option value="{text(value)}">{text(label)}</option>' for value, label in values)
        return f'<label>{text(name.capitalize())} <select name="{name}"><option value="">any</option>{choices}</select></label> '

    def row(record, brief):
        decision, state = note(record), facts(record)
        fields = [("Next", text(f"{record['next']['by']}: {record['next']['action']}"))]
        if record["reconsider"]:
            fields.append(("Changed since the decision", "<ul>" + "".join(
                f"<li>{text(reason)}</li>" for reason in record["reconsider"]) + "</ul>"))
        fields += [(label, text(decision[key])) for label, key in FIELDS if decision.get(key)]
        if doubts := uncertain(record):
            fields.append(("Still uncertain", text(" ".join(doubts))))
        fields += [(f"Entry: {name}", text(f"{OUTCOMES[entry['outcome']]}. {entry.get('recommendation', '')}"))
                   for name, entry in decision.get("entries", {}).items() if entry.get("outcome")]
        fields.append(("What it is", text(described(record))))
        if decision.get("suggested"):
            fields.append(("Suggested entry", text(decision["suggested"])))
        if listed := concerns(record):
            fields.append(("Concerns", "<ul>" + "".join(f"<li>{text(item)}</li>" for item in listed) + "</ul>"))
        if near := neighbours(record):
            fields.append(("Closest alternatives", "<ul>" + "".join(
                f"<li>{anchor(name, url)} {text(where)}: {text(difference)}</li>" for name, url, where, difference in near) + "</ul>"))
        for item in record["items"]:
            if item.get("lenses"):
                fields.append((f"Look for: {item['name']}", "<ul>" + "".join(
                    f"<li>{text(kind)}: {text(LENSES[kind])}</li>" for kind in item["lenses"]) + "</ul>"))
            fields.append((f"Checks: {item['name']}", "<ul>" + "".join(
                f'<li><span class="{re.sub("[^a-z]", "", result["status"])}">{text(name)}: {text(result["status"])}</span>. '
                f'{text(result["reason"])} {text(f"({result['basis']})" if result["basis"] else "")} '
                + (f'<i>Answered before this changed: {text(result["earlier"]["reason"])}</i> ' if result.get("earlier") else "")
                + " ".join(anchor("evidence", entry["url"]) for entry in result["evidence"]) + "</li>"
                for _, name, result in by_question(item)) + "</ul>"))
        if decision.get("evidence"):
            fields.append(("Evidence", "<ul>" + "".join(
                f"<li>{anchor(entry['note'], entry['url'])}</li>" for entry in decision["evidence"]) + "</ul>"))
        if decision.get("draft"):
            fields.append(("Draft reply", f"<blockquote>{text(decision['draft'])}</blockquote>"))
        names = ", ".join(item["name"] for item in record["items"]) or record["title"]
        ends = f" · approval ends {local_time(record['hosted']['deadline'])}" if record["hosted"]["deadline"] else ""
        shown = [("Next", f"{record['next']['by']}: {record['next']['action']}")]
        if not brief:
            closest = "; ".join(f"{name}: {difference}" for name, _, _, difference in neighbours(record)[:1])
            shown = [("For", decision.get("for") or "not assessed"),
                     ("Against", decision.get("against") or " ".join(concerns(record)) or "not assessed"),
                     ("Closest", closest or "no match found"), *shown]
        if changed := news_of(record):
            shown.append(("Since the last run", ", ".join(changed)))
        return (
            f'<details data-queue="{text(queue_of[record["number"]])}" data-decision="{text(record["outcome"] or "none")}" '
            f'data-kind="{text(group(record))}" data-merge="{state["merge"]}">'
            f'<summary><b>#{record["number"]} {text(names)}</b> {text(outcome(record))}. {text(recommendation(record))}'
            + "".join(f'<span class="meta"><b>{label}:</b> {text(value)}</span>' for label, value in shown)
            + f'<span class="meta">{text(readiness(record))}{ends} · checks {text(state["hosted"])} · '
            f'local links {text(state["local"])} · merge {state["merge"]} · review {text(state["human"])}</span></summary><dl>'
            f'<dt>Links</dt><dd>{anchor("pull request", record["url"])} · {anchor("diff", record["url"] + "/files")} · '
            f'{anchor("checks", record["url"] + "/checks")}'
            + "".join(f' · {anchor(item["name"], item["url"])}' for item in projects(record)) + "</dd>"
            + "".join(f"<dt>{text(label)}</dt><dd>{value}</dd>" for label, value in fields) + "</dl></details>")

    queues = arranged(records)
    queue_of = {record["number"]: title for title, found in queues.items() for record in found}
    sections = "".join(
        f"<section><h2>{text(title)} · {len(found)}</h2>" + "".join(row(record, title in WAITING) for record in found)
        + "</section>" for title, found in queues.items())
    allowed = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; '
        f'script-src \'sha256-{allowed}\'; base-uri \'none\'; form-action \'none\'">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>awesome-tf reviews</title>'
        f"<style>{STYLE}</style></head><body><h1>Open pull requests</h1>"
        f'<p>Read {text(local_time(snapshot["read"]))} New York time against {text(snapshot["base"][:12])}.</p>'
        '<header><form><label>Find <input name="text" type="search"></label> '
        + options("queue", [(title, title) for title in queues]) + options("decision", [("none", UNDECIDED), *OUTCOMES.items()])
        + options("kind", [(name, name) for name in sorted({group(r) for r in records.values()})])
        + options("merge", [(name, name) for name in ("clean", "conflict", "unknown")])
        + f'<output id="count"></output></form></header>{sections}<script>{SCRIPT}</script></body></html>\n')


def write(directory, snapshot, records, news):
    details_directory = directory / "pr"
    details_directory.mkdir(parents=True, exist_ok=True)
    for path in details_directory.glob("*.md"):
        if path.stem not in records:
            path.unlink()
    for number, record in records.items():
        (details_directory / f"{number}.md").write_text(details(record))
    (directory / "index.md").write_text(index(snapshot, records, news))
    (directory / "summary.md").write_text(compact(snapshot, records))
    (directory / "index.html").write_text(page(snapshot, records))
