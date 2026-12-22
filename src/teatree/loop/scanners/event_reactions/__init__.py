"""The ordered reactions to an incoming event: the registered handler first, then each family in decision order.

A family module exposes ``REACTIONS``, each an ``EventHandler`` naming the loop whose preset gates it; a webhook and a
poll of one change reach the same reactions through ``ingest``. A reaction runs once its loop admits it and is recorded
on the event once it went through; after a failure it may run again, so it must be safe to repeat.
"""
