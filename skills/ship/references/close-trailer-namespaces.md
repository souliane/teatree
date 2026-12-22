# Per-Namespace Close-Trailer Gate (`close_trailer_banned_namespaces`)

Some namespaces drive their issue lifecycle through a separate workflow and forbid the platform's auto-close behaviour entirely. The instance declares those namespaces as `close_trailer_banned_namespaces` in the overlay's entry of the stored `overlays` row (fnmatch patterns over `namespace/repo`, for example `["my-group/*"]`).

When the target PR/MR repo matches one of these fnmatch patterns and the body still carries a `Closes|Fixes|Resolves` trailer (the `part of` and full-URL variants too), `ShipExecutor.build_pr_spec` silently strips those lines before opening the PR — the publish proceeds, the issue does not auto-close on merge. An overlay declaring no namespaces keeps legacy behaviour. This is the namespace-scoped sibling of the overlay-scoped `forbid_close_keywords` gate which refuses the publish entirely.
