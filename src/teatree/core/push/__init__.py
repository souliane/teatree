"""What a push may carry: the fast lane, the range it scans and the checks over the commits it adds.

``judged_push`` is the one place a branch push is sent: the commit the gates judged, by its id.
``fast_push`` is the leak-gated fast delivery lane; ``push_range``
resolves the commit/diff range its leak gates scan (the already-public tips a
push is measured against). ``new_commit_gate`` is what ``t3 push`` asks of the
commits the remote does not hold: ``commit_trailers`` for the banned trailers and
``factory_commit_identity`` for who wrote them. Imported by submodule path; no
eager re-export (mock.patch targets name the defining submodule).
"""
