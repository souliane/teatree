# Behavioral eval results

The current results page is generated from the factory's recorded scheduled local runs with `t3 eval page`. It shows the latest run date, verdict counts, cost, and failing scenarios; a run older than one week is marked STALE, and a run that graded no scenarios is marked MEASURED NOTHING.

Run `t3 eval page --out results.md` to save the current page. This repository file contains no live control-database results.

Historical scheduled CI results, when available, are in [weekly.md](weekly.md).

## Recorded review decisions

Run `t3 eval corpus review-decisions` to replay the archived reviews of a recovery defect and its verified repair. The same PostgreSQL behavior test fails on the defective head and passes on the repaired head. The clean label covers that change. Each output row identifies the reviewed repository and full commit. The summary counts a missed defect when a reviewer approves a defective change and a false alarm when a reviewer holds a clean change. The default corpus grade and the model-free eval lane include this replay.

To compare another review run, pass `--decisions path/to/decisions.jsonl`. Supply one JSON object per reviewed change with `slug`, `reviewed_sha`, and the recorded `verdict` (`hold`, `merge_safe`, or `unverified`). Use one reviewer per file. A missing or unverified decision remains ungraded and makes the command exit nonzero. To grade different changes, pass `--labels path/to/labels.jsonl` with both clean and defective examples. Each label carries the same repository and head, `condition` (`clean` or `defect`), and independent `evidence`.
