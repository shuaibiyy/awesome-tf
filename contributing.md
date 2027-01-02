# Contribution guidelines

* Practice common sense and observe applicable [Awesome List Guidelines](https://github.com/sindresorhus/awesome/blob/main/contributing.md).
* Proof-read yourself.
* Please be nice.
* Be brave with contributing and commenting.
* Consider if the item you're adding to the list is actually pretty useful and/or exciting for the Terraform community or newcomers.
* In case we gather a lot of links that are kinda-useful, but not exactly awesome, we could create another list within the repo.

## Submitting a project

* Self-submissions and commercial projects are welcome. Disclose any material affiliation in the PR: maintaining the project, working for the organization, or being compensated to promote it.
* Include the canonical HTTPS project/product URL, documentation, and source repository if available. Open source is not required. Briefly explain its Terraform use case and provide a usage example, demo, or other evidence of current availability if the links alone are insufficient.
* Say what the project adds that the closest entry does not. Working well is not enough on its own: an entry should help someone who uses Terraform or OpenTofu choose it over what is already listed.
* Submit one project per pull request. If several belong together, name each of them in the description.
* Tell us what a reviewer cannot see from the link:
  * a hosted tool: how to try it, what it costs, and what happens to state, plans and credentials
  * a security, cost or diagram tool: what it cannot detect, estimate or draw
  * an AI tool: a Terraform example that someone can repeat, and what is sent to which service
* Put the entry in alphabetical order if its section is sorted, and otherwise next to similar entries. Add :heavy_dollar_sign: at the end when the project itself costs money. A free provider for a paid service does not need it.
* Use a neutral, factual description in the appropriate category. Avoid marketing slogans. A landing page without substantive project information may be declined. Check for existing entries, including other names for the same product; explain why a separate entry is useful.
* Check the links yourself. If automated access is blocked, explain how a reviewer can verify the resource. A checker failure or temporary outage alone does not establish deception.
* If a maintainer asks for a change, reply within 60 days, even if only to say that you need more time. After that we may close the pull request. You are welcome to ask us to reopen it, or to send a new one, at any time.

## Reviewing a project

New project/tool additions should receive substantive human review before merging; passing CI alone is insufficient. A reviewer should check that the linked project matches the description, has useful documentation (including for proprietary products), and provides reasonable evidence that it exists and is usable. Confirm the category, neutral wording, disclosure, and any material contradictions in the submission.

Consider maintenance context such as release notes, documented limitations, and support information where available. No minimum stars, age, or contributor count is required. New accounts, commercial projects, affiliation, and outages are not grounds on their own to infer abuse. If evidence is insufficient, request clarification or defer inclusion.

CI fills in a review checklist in the job summary and posts notices that point out possible duplicates, tracking parameters, edited descriptions, missing affiliation, and unclear use of :heavy_dollar_sign:. They come from simple pattern matching: use them as prompts, not as reasons to accept or decline. No notice does not mean the entry was reviewed, and a check marked "unknown" is one nobody has answered.

Maintainers can compare submissions with each other and keep their decisions locally. This needs Python 3.12, Git 2.38, `gh` and `lychee`, or later versions, and never changes anything on GitHub:

```sh
python3 .github/scripts/review_prs.py --all           # review every open pull request
python3 .github/scripts/review_prs.py 123             # the same, and print one of them
python3 .github/scripts/review_prs.py --all --offline # again, from saved data
```

Reports, evidence, and decisions are saved in `~/.local/share/awesome-tf-reviews`. [The maintenance guide](.github/maintenance.md) describes the weekly routine and how to record a decision.

Treat bot-blocked or excluded URLs as requiring manual verification. Any new checker exception should be narrowly scoped and explain the independent verification; do not bypass failures merely to obtain a green check.
