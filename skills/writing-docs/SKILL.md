---
name: writing-docs
description: Derive or refresh one mechanism documentation page from its mapped source and report the claims checked. Used by documentation authors and the weekly documentation refresh.
compatibility: Linux, git, Python.
requires:
  - rules
eval_exempt: Page boundaries and source references are exercised by the documentation checker and refresh-scope integration tests; explanatory claims receive independent review.
metadata:
  version: 0.0.1
---

# Writing docs

Read `skills/rules/RULES.md` first. Work on the supplied page, map entry,
source diff and mode (`new`, `refresh` or `audit`). Follow
[the page contract](references/page-contract.md). The selected page and its
source mapping define the task; a nearby file is evidence, not permission to
expand the edit.

Read the mapped source and the tests that observe each claim. Explain the
purpose, mechanism, invariant and practical cost in present tense. Use ordinary
Markdown, short paragraphs and a small diagram when it clarifies the flow.
Cite source as `path::Symbol`; numeric source citations drift.

Write plainly and modestly, without promotional claims or comparisons that
lecture the reader. Describe what the code implements now. Distinguish a
checked behavior from an inference. An unverifiable statement becomes a
question in the claims report, not a confident sentence in the page.

Edit only the named page and its allowed map metadata. Preserve generated
blocks byte for byte; their producer owns updates outside a refresh. Rules, other pages
and global map configuration are outside this contract. Refresh mode changes
only the selected page and its review stamp. Audit mode changes no file.

Run the documentation checker and the applicable scope check. Return the page
path, `changed` or `unchanged` with a reason, the base reviewed, checked source
symbols and remaining questions. The weekly run follows
[the refresh contract](references/weekly-refresh.md).
