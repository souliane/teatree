"""The directive-driven self-modification loop.

Turns a plain-language directive about teatree's own behavior into an admitted,
typed design contract: the words are captured verbatim with ONE owner question,
for always or just this once, asked before anything is done
(``core/asking/standing_question``); on the owner's always answer they are interpreted
into a :class:`~teatree.core.models.mechanism_sketch.MechanismSketch` by a headless
read-only pass (:mod:`interpret`) and admitted on that same answer
(:mod:`standing_answer`), then implemented, configured and verified.

The safety model: interpretation is headless, the decision is human, and
``Directive.admit`` RAISES without their consumed answer from an owner channel —
there is no auto-admit path. Capture stays explicit: ambient directive detection
is deleted, and the two doors are the session's ``directive capture`` and an
admin's chat message read as a standing rule.
"""
