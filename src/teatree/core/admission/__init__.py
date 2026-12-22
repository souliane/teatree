"""Admission leaves — which lane a dispatch spends on, and whether that lane is parked.

The lane resolution (:mod:`~teatree.core.admission.dispatch_lane`) and the metered
park signal (:mod:`~teatree.core.admission.metered_park`) the governor judges it against.
Its own tach node, so the governor reaches the signal through a DECLARED edge rather
than a function-scoped import tach's acyclic guard cannot see. Imported by submodule
path; no eager re-export (mock.patch targets name the defining submodule).
"""
