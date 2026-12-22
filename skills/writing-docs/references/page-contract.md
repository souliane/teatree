# Page contract

The input names a repository, one existing or new page, its map entry, the
review base, changed source paths, source diff and mode. Reject a missing or
ambiguous selection before editing. A source mapping is a reading boundary;
follow imports when necessary to verify a claim and record those sources.

Read the current page, its generated regions, mapped source and relevant
behavioral tests. Record each material claim beside the source that supports
it. A symbol's existence alone does not prove the behavior attributed to it.
Run the smallest public behavior probe that observes a disputed claim.

Keep the explanation readable on its own: purpose, important boundaries,
runtime flow, invariant and cost. Link to generated reference for inventories.
Use `path::Class.method` for a precise source citation. Preserve stable page
anchors and existing cross-links when editing a heading.

In `new` mode create only the named page and its assigned map entry. In
`refresh` mode preserve the mapping and change only its review stamp after
checking all material claims. In `audit` mode return findings without edits.
Generated regions are owned by their renderer in every mode.

The report contains `page`, `status`, `reason`, `reviewed_base`,
`claims_checked` and `questions`. Each checked claim identifies its source and
observed behavior. A page that needs no prose change still records the review
and advances its stamp against the source actually inspected.
