"""Render review records as Markdown and as a local HTML page. All submitted text is escaped."""

import base64
from datetime import datetime
import hashlib
import html
import re
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from review_model import QUEUES, UNKNOWN, escape_markdown, tasks

NEW_YORK = ZoneInfo("America/New_York")
KINDS = {"provider": "Providers", "module": "Modules and examples", "tool": "Tools", "platform": "Platforms",
         "learning": "Learning", "maintenance": "Repository maintenance"}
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
    return listed + [f"Reconsider: {reason}." for reason in record.get("reconsider", [])]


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


def arranged(records):
    """Yield each queue with its groups, so similar submissions sit together."""
    for queue, title in QUEUES.items():
        groups = {}
        for record in sorted(records.values(), key=lambda record: record["number"]):
            if record["queue"] == queue:
                groups.setdefault(group(record), []).append(record)
        yield queue, title, dict(sorted(groups.items()))


def deadlines(records):
    waiting = [record for record in records.values() if record["hosted"]["deadline"]]
    return sorted(waiting, key=lambda record: record["hosted"]["deadline"])


def details(record):
    """Render one record in full."""
    decision, state = note(record), facts(record)
    lines = [f"# {link(f'#{record['number']}', record['url'])} {escape_markdown(record['title'])}", "",
             f"**{QUEUES[record['queue']]}** · {escape_markdown(group(record))}"
             + (" · draft" if record["draft"] else ""), "",
             f"**Next ({record['next']['by']}):** {escape_markdown(record['next']['action'])}", "",
             escape_markdown(described(record)), ""]
    if projects(record):
        lines += ["Project: " + ", ".join(link(item["name"], item["url"]) for item in projects(record)), ""]
    for title, key in (("Strongest case for inclusion", "for"), ("Strongest case against", "against"),
                       ("Question to settle", "question"), ("Reconsider when", "reopen"), ("Missing", "missing"),
                       ("Who can resolve it", "who"), ("Hold", "hold")):
        if decision.get(key):
            lines += [f"**{title}:** {escape_markdown(decision[key])}", ""]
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
        lines += [f"Proposed: {escape_markdown(item['text'])}", "", "| Check | Status | Why | Basis | Evidence |",
                  "|---|---|---|---|---|"]
        for name, result in item["checks"].items():
            proof = ", ".join(link(entry.get("note") or urlsplit(entry["url"]).netloc, entry["url"])
                              + (f" ({entry['checked'][:10]})" if entry.get("checked") else "")
                              for entry in result["evidence"])
            lines.append(f"| {name} | {result['status']} | {escape_markdown(result['reason'])} | {result['basis']} | {proof} |")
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
        lines.append(f"Decision recorded {decision['reviewed']['date']}.")
    return "\n".join(lines) + "\n"


def index(snapshot, records, news):
    counts = {queue: sum(record["queue"] == queue for record in records.values()) for queue in QUEUES}
    lines = ["# Open pull requests", "",
             f"Read {local_time(snapshot['read'])} New York time against {snapshot['base'][:12]}. "
             f"{len(records)} of {len(snapshot['pulls'])} open pull requests are in this report.", "",
             "| Queue | Count |", "|---|---|", *(f"| {QUEUES[queue]} | {count} |" for queue, count in counts.items()), ""]
    if news["added"] or news["closed"]:
        lines += [f"Since the last run: opened {', '.join('#' + number for number in news['added']) or 'none'}; "
                  f"closed {', '.join('#' + number for number in news['closed']) or 'none'}.", ""]
    if waiting := deadlines(records):
        lines += ["## Workflow approvals ending first", "",
                  "Approving a run starts the checks. It does not accept the entry.", "",
                  "| PR | Ends, New York time | Queue |", "|---|---|---|"]
        lines += [f"| {link(f'#{record['number']}', record['url'])} | {local_time(record['hosted']['deadline'])} | "
                  f"{QUEUES[record['queue']]}{' · hold' if note(record).get('hold') else ''} |" for record in waiting[:8]] + [""]
    if flagged := [record for record in records.values() if record.get("reconsider")]:
        lines += ["## Decisions to reconsider", "",
                  *(f"- {link(f'#{record['number']}', record['url'])}: {escape_markdown('; '.join(record['reconsider']))}"
                    for record in flagged), ""]
    for queue, title, groups in arranged(records):
        lines += [f"## {title} · {counts[queue]}", ""]
        for name, members in groups.items():
            lines += [f"### {escape_markdown(name)}", "",
                      "| PR | Project | What it is | Strongest case for | Concerns | Closest alternatives | Next action | "
                      "Checks | Approval ends | Local | Merge | Review |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
            for record in members:
                state = facts(record)
                near = "<br>".join(f"{link(name, url)}: {escape_markdown(difference)}"
                                 for name, url, _, difference in neighbours(record)[:3])
                lines.append("| " + " | ".join([
                    f"{link(f'#{record['number']}', record['url'])}, [diff]({record['url']}/files), "
                    f"[details](pr/{record['number']}.md)",
                    ", ".join(link(item["name"], item["url"]) for item in projects(record)) or "repository",
                    escape_markdown(described(record)), escape_markdown(note(record).get("for", "not assessed")),
                    escape_markdown(" ".join(concerns(record))) or "none recorded", near or "no match found",
                    escape_markdown(record["next"]["action"]), f"[{state['hosted']}]({record['url']}/checks)",
                    local_time(record["hosted"]["deadline"]) if record["hosted"]["deadline"] else "",
                    state["local"], state["merge"], state["human"]]) + " |")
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
dl{display:grid;grid-template-columns:11rem 1fr;gap:.4rem 1rem;margin:.75rem 0 .5rem 1.1rem}dt{color:#59636e}dd{margin:0}
ul{margin:0;padding-left:1.1rem}.verified{color:#12683a}.concern{color:#a03a00}.unknown{color:#59636e}
blockquote{margin:0;padding-left:.75rem;border-left:3px solid #d9dde1;white-space:pre-line}
@media(max-width:700px){dl{grid-template-columns:1fr}}
@media(prefers-color-scheme:dark){body,header,input,select{background:#14171a;color:#e6e9ec}header,details{border-color:#30363d}
.verified{color:#6cc592}.concern{color:#f0a070}a{color:#8ab8ff}dt,.unknown,summary .meta{color:#a3adb7}}"""

SCRIPT = """const rows=[...document.querySelectorAll('details')],f=document.forms[0];
function show(){const t=f.text.value.toLowerCase();let n=0;
for(const r of rows){const ok=['queue','kind','hosted','merge'].every(k=>!f[k].value||r.dataset[k]===f[k].value)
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

    def row(record):
        decision, state = note(record), facts(record)
        fields = [("Next action", text(record["next"]["action"])), ("What it is", text(described(record)))]
        fields += [(label, text(decision[key])) for label, key in (
            ("Strongest case for", "for"), ("Strongest case against", "against"), ("Question", "question"),
            ("Suggested entry", "suggested"), ("Reconsider when", "reopen"), ("Missing", "missing"),
            ("Who can resolve it", "who"), ("Hold", "hold")) if decision.get(key)]
        if listed := concerns(record):
            fields.append(("Concerns", "<ul>" + "".join(f"<li>{text(item)}</li>" for item in listed) + "</ul>"))
        if near := neighbours(record):
            fields.append(("Closest alternatives", "<ul>" + "".join(
                f"<li>{anchor(name, url)} {text(where)}: {text(difference)}</li>" for name, url, where, difference in near) + "</ul>"))
        for item in record["items"]:
            fields.append((f"Checks: {item['name']}", "<ul>" + "".join(
                f'<li><span class="{re.sub("[^a-z]", "", result["status"])}">{text(name)}: {text(result["status"])}</span>. '
                f'{text(result["reason"])} ' + " ".join(anchor("evidence", entry["url"]) for entry in result["evidence"]) + "</li>"
                for name, result in item["checks"].items()) + "</ul>"))
        if decision.get("evidence"):
            fields.append(("Evidence", "<ul>" + "".join(
                f"<li>{anchor(entry['note'], entry['url'])}</li>" for entry in decision["evidence"]) + "</ul>"))
        if decision.get("draft"):
            fields.append(("Draft reply", f"<blockquote>{text(decision['draft'])}</blockquote>"))
        names = ", ".join(item["name"] for item in record["items"]) or record["title"]
        ends = f" · approval ends {local_time(record['hosted']['deadline'])}" if record["hosted"]["deadline"] else ""
        unknown = sum(result["status"] == UNKNOWN for item in record["items"] for result in item["checks"].values())
        return (
            f'<details data-queue="{record["queue"]}" data-kind="{text(group(record))}" '
            f'data-hosted="{text(record["hosted"]["state"])}" data-merge="{state["merge"]}">'
            f'<summary><b>#{record["number"]} {text(names)}</b> {text(record["next"]["action"])}'
            f'<span class="meta">{text(state["hosted"])}{ends} · local links {text(state["local"])} · merge {state["merge"]} · '
            f'review {text(state["human"])} · {unknown} unknown checks</span></summary><dl>'
            f'<dt>Links</dt><dd>{anchor("pull request", record["url"])} · {anchor("diff", record["url"] + "/files")} · '
            f'{anchor("checks", record["url"] + "/checks")}'
            + "".join(f' · {anchor(item["name"], item["url"])}' for item in projects(record)) + "</dd>"
            + "".join(f"<dt>{text(label)}</dt><dd>{value}</dd>" for label, value in fields) + "</dl></details>")

    sections = "".join(
        f'<section><h2>{text(title)}</h2>' + "".join(
            f"<section><h3>{text(name)}</h3>{''.join(map(row, members))}</section>" for name, members in groups.items())
        + "</section>" for _, title, groups in arranged(records) if groups)
    states = sorted({record["hosted"]["state"] for record in records.values()})
    allowed = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; '
        f'script-src \'sha256-{allowed}\'; base-uri \'none\'; form-action \'none\'">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>awesome-tf reviews</title>'
        f"<style>{STYLE}</style></head><body><h1>Open pull requests</h1>"
        f'<p>Read {text(local_time(snapshot["read"]))} New York time against {text(snapshot["base"][:12])}.</p>'
        '<header><form><label>Find <input name="text" type="search"></label> '
        + options("queue", QUEUES.items()) + options("kind", [(name, name) for name in sorted({group(r) for r in records.values()})])
        + options("hosted", [(state, HOSTED.get(state, state)) for state in states])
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
