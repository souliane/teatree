"""The ruff switch that keeps a run from writing, whatever the repo config's `fix` says."""

# `run lint` READS the tree, it never writes to it: a repo may set `fix = true`, and naming a path overrides
# `extend-exclude`. Writing stays explicit: extra args come last, so `t3 <overlay> run lint -- --fix` opts back in.
RUFF_READ_ONLY = "--no-fix"
