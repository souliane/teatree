"""The settings seam's default: the composed overlay class, its config hooks and the leaf modules they read.

:mod:`.config` holds the config and metadata hooks, :mod:`.overlay` the composed class, and the
``*_facet`` modules the hook groups that own their logic (review and merge guardrails, run-time
seams, connector seams). The package imports nothing, so a leaf such as :mod:`.overlay_settings`
never loads the composed class.
"""
