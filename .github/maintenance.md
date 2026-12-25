# Maintaining the list

`review-backlog` runs every Monday and reads all open pull requests. Its job summary shows what needs a look. The `reviews` artifact has the details. Neither recommends what to accept: that stays with a maintainer.

## Each week

1. **Refresh.** Run `python3 .github/scripts/review_prs.py --all` and open `report/index.html` in the data directory. Start with approvals that end soon and decisions that need another look.
2. **Start checks.** GitHub ends a workflow that waits 30 days for approval. Approve it once the entry is worth including. An author who has to change something will push again, and that starts a new run. Read the diff first, and check that it changes only what the description says.
3. **Review.** Open the project. Answer the unknown checks, compare it with the closest entries and other open submissions, and [record the decision](#decisions).
4. **Reply once.** Ask for everything in one comment, with suggested wording. Do not send reminders; the next push or edit brings the pull request back into the report.
5. **Merge one at a time.** Merge the commit you reviewed, wait for the checks on master, and thank the author. When declining, explain why and what would change the answer.

## Decisions

A decision is one of these. What has to happen before it can be carried out, such as a conflict or a waiting check, is shown next to it.

| Decision | Use it when | Also needs |
|---|---|---|
| `accept` | It belongs on the list as submitted. | Answers for `purpose`, `value` and `usability` |
| `edits` | It belongs on the list after a small fix that a maintainer can make, such as wording or the section. | The same answers |
| `changes` | The author has to change or show something first. | `draft`: the reply |
| `maintainer` | The evidence is in, and the answer is still a matter of judgment. | `question` |
| `decline` | It does not belong on the list as it is. | `change`: what would change that |
| `defer` | It cannot be judged now. | `change`: what is missing |

Each one needs `--action`, and with `--set` a one-sentence `recommendation` and the strongest reason `for` and `against`. Ask the author for everything that would change the decision, so that nobody does the work and is declined anyway. When a pull request adds several projects, decide on each of them with `--entry NAME=accept` and `--answer NAME:value="..."`.

Before accepting an entry, answer why a Terraform user would care, what it adds to the list, and whether it works. A project can work well and still add too little: compare it with the closest entries, and prefer the one that helps readers most. The report lists what to look for in each kind of project. Its prompts come from pattern matching, so look before you act on one.

These cannot be detected and need a person: thin wrappers, support for Terraform that is only incidental, copies under a new name, and features that are advertised but do not work.

```sh
python3 .github/scripts/review_prs.py 123 --decide accept --action "Merge." --set recommendation="Include it." \
  --set for="Fills a gap." --set against="It is new." --set change="A listed tool gains the same feature." \
  --answer purpose="Shows which modules a plan changes." --answer value="Nothing listed does this." \
  --answer usability="Ran it on a sample plan."
python3 .github/scripts/review_prs.py 123 --confirm "The new license is still open source."
```

A decision keeps what it was based on: the proposed text, the evidence, and the projects it was compared with. When one of those changes, the report says what changed and stops showing the decision as ready. Look again, then confirm or replace it. New stars, dates and unrelated commits do not count.

Decisions are working notes. They stay in the data directory on your machine, and `review-backlog` never shows them.

## When something is stuck

| Problem | What to do |
|---|---|
| Approval is pending, but the run is old | An old run uses the checks from when it was created. If those have changed since, update the branch instead of approving it. |
| The run expired | GitHub does not rerun workflows created over a month ago. Use "Update branch" with a merge commit, then approve the new run. |
| "Update branch" is not available | Ask the author to merge master. Do not close and reopen the pull request, or push an empty commit. |
| A neighboring entry causes a conflict | If the author allows edits, merge master into the branch and keep both entries in order. While resolving it, do not change the author's text or rewrite their commits. |
| A link is reported as unverified | Open it by hand. A blocked or rate-limited page does not mean that the project is gone. |
| The run stops because the quota is used up | Run it again after the time it names. What was read is kept. |

Entries sit next to each other, so merging one often conflicts with submissions next to it. Merge the ones without neighbors first, and hold an entry when it would block several authors who are still making changes.

## Inactive pull requests

A maintainer may close a pull request when its author has not responded for 60 days to a request that they can act on.

- **Start:** the day the latest such request was posted, or the day this convention was adopted if that is later.
- **Restart:** any substantive activity by the author, such as a push, an answer, a question, or a note that they need more time.
- **Does not count:** time spent waiting for a maintainer, a workflow approval, a failing check that the author did not cause, or an outage.
- **How to close:** by hand, one at a time. Say what is still open, thank the author, and invite them to ask for it to be reopened or to send a new one. Do not send reminders first, and do not use a bot.

## Conventions

- **Paid marker:** use :heavy_dollar_sign: when the listed project itself costs money. A free provider for a paid service does not need it.
- **Own projects:** a maintainer with an interest in a submission, or in one it competes with, leaves the decision to someone else. Record why with `--set independent="..."`.
- **Tests that were not run:** say so. Reading the documentation and running the project are different kinds of evidence.
