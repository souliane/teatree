# The verdict envelope — rubric grades

## The Envelope Also Carries the Rubric Grades (Non-Negotiable)

The rubric done-gate is unconditional, and the cold reviewer is its ONLY automatic producer — you are the independent verifier it requires (grader ≠ maker) and the one actor that read the tree. So the verdict envelope carries `rubric_grades` beside `findings`, and `teatree.agents.review_envelope_recorder.record_returned_review_envelope` stamps them:

```json
"rubric_grades": [{"ordinal": 0, "text_hash": "<hash from brief>", "status": "pass", "rationale": "<the test that proves it>", "dependencies": ["<required implementation path>", "<required test path>"]}]
```

List each repository-relative implementation, configuration and test path that the criterion requires. With no dependency paths, the grade covers the entire reviewed tree.

Grade **every** criterion in `TICKET RUBRIC`, using its `text_hash`. Missing one refuses the verdict and all grades, preserving the review claim for retry. A `pass` cites any test in free-form prose; a `fail` needs no citation and no bypass overrides it. No block means no grades are owed.

A merge-safe review returned while CI is pending can be recorded when checks turn green at the reviewed commit.
The wait expires one review-claim lifetime after the review returns. After expiry the attempt records the reason,
and the commit needs a fresh review even if CI turns green later.

`t3 <overlay> ticket rubric-grade` stays the **operator's** manual seam. Do not reach for it as the reviewer: a grade written there lands outside the transaction that records your verdict, so a refused grade could no longer roll the verdict back.

**Return the review's own evidence in the result envelope.** The recorder writes
`review_context` (the fetched work item, downloaded documents, and analysis),
`anti_vacuity` (AC coverage and RED proofs or `no_new_tests`), and, for a combined
changeset, `integration_review.repos` covering each distinct ticket repo, with
the full head reviewed in each in `review_verdict.reviewed_heads`. Bare
names and full paths for one repo count once. The reviewing brief lists them as the
recorder compares them, and a refusal names the ones left out. The PR's owning ticket receives
the evidence; missing required evidence refuses a merge-safe result.

For a manual review, the equivalent commands remain available:

```bash
# the integration-review gate reads
t3 <overlay> review record-evidence <ticket-id> --kind integration_review --head-sha "$(git rev-parse HEAD)" \
  --repos <repo-a>,<repo-b> --heads <repo-a>=<full-sha>,<repo-b>=<full-sha>

# the review-context gate reads
t3 <overlay> lifecycle record-review-context <ticket-id> --work-item <url> --documents <urls> --analysis <how-checked>

# a verdict recorded WITHOUT --ticket-id does not satisfy
# the reviewed-state gate — pass it every time
t3 <overlay> review record --ticket-id <ticket-id> ...
```

A verdict the reviewer returned as raw prose is recorded through the one hand path, `t3 <overlay> review hand-merge <pr-id> <slug> --envelope-file <reply> --order-text <order>`. It checks the envelope's keys, shape and enums, every NIT comment, the live head and the order text before it writes; a rejected NIT, an invalid enum, a moved head or a stale order (`STALE_ORDER`) leaves no `ReviewVerdict` row.
