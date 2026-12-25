# Maintaining the list

`review-backlog` runs every Monday and reads all open pull requests. Its job summary shows what needs a look. The `reviews` artifact has the details. Neither recommends what to accept: that stays with a maintainer.

## Each week

1. **Refresh.** Run `python3 .github/scripts/review_prs.py --all` and open `report/index.html` in the data directory. Start with approvals that end soon and decisions marked "reconsider".
2. **Start checks.** GitHub ends a workflow that waits 30 days for approval. Read the diff first, and check that it changes only what the description says. Starting the checks does not accept the entry.
3. **Review.** Open the project. Answer the unknown checks, compare it with the closest entries and other open submissions, and record the decision with `--decide`.
4. **Reply once.** Ask for everything in one comment, with suggested wording. Do not send reminders; the next push or edit brings the pull request back into the report.
5. **Merge one at a time.** Merge the commit you reviewed, wait for the checks on master, and thank the author. When declining, explain why and what would change the answer.

## When something is stuck

| Problem | What to do |
|---|---|
| Approval is pending, but the run is old | An old run uses the checks from when it was created. If those have changed since, update the branch instead of approving it. |
| The run expired | GitHub does not rerun workflows created over a month ago. Use "Update branch" with a merge commit, then approve the new run. |
| "Update branch" is not available | Ask the author to merge master. Do not close and reopen the pull request, or push an empty commit. |
| A neighboring entry causes a conflict | If the author allows edits, merge master into the branch and keep both entries in order. Do not change the author's text or rewrite their commits. |
| A link is reported as unverified | Open it by hand. A blocked or rate-limited page does not mean that the project is gone. |

Entries are sorted, so merging one often conflicts with submissions next to it. Merge the ones without neighbors first, and hold an entry when it would block several authors who are still making changes.

## Inactive pull requests

A maintainer may close a pull request when its author has not responded for 60 days to a request that they can act on.

- **Start:** the day the latest such request was posted, or the day this convention was adopted if that is later.
- **Restart:** any substantive activity by the author, such as a push, an answer, a question, or a note that they need more time.
- **Does not count:** time spent waiting for a maintainer, a workflow approval, a failing check that the author did not cause, or an outage.
- **How to close:** by hand, one at a time. Say what is still open, thank the author, and invite them to ask for it to be reopened or to send a new one. Do not send reminders first, and do not use a bot.

## Conventions

- **Paid marker:** use :heavy_dollar_sign: when the listed project itself costs money. A free provider for a paid service does not need it.
- **Own projects:** a maintainer with an interest in a submission, or in one it competes with, leaves the decision to someone else.
- **Tests that were not run:** say so. Reading the documentation and running the project are different kinds of evidence.
