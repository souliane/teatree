"""Push-vs-pull routing for the owner DM — the deny-by-default interruption gate.

A DM interrupts a person, so it is the right vehicle for exactly one class of message:
something needs the owner's decision and nothing proceeds without it. Everything else
teatree emits — sweep skips, backlog ages, CI and PR states, watchdog findings — is
material the owner should be able to go and READ when they choose, and it is unbounded
in volume, so it reliably drowns the class that does.

:class:`~teatree.core.modelkit.notify_policy.NotifyAudience` answers "who is this for"
and denies ``INTERNAL`` by default. It cannot answer "does this deserve an interruption",
because the four owner audiences are declared per call site: writing
``audience=ADMIN_ESCALATION`` ships a DM, so adding a new alarm is cheaper than asking
whether it earns one. This module is the missing half — one classifier the egress
consults, with :attr:`DmChannel.PULL` as the answer for every signal not named in
:data:`PUSH_SIGNALS`. A new alarm therefore cannot reach the DM by being *written*; it
reaches it only by being *registered here*, which is the conversation the gate exists
to force.

A key is PUSH iff one of its colon-delimited prefixes is registered, so a registrant
picks the granularity it needs: ``watchdog:compose-up-failed`` pages for a dead stack
while ``watchdog:red`` stays pull. A registry keyed on recurring signals cannot serve
the ONE-OFF, a message somebody asked to be sent. ``classify``'s ``requested_push`` is
that case: set by the surface a person or an agent invokes (`t3 <overlay> notify dm`,
the MCP `notify_user` tool), never by an alarm call site — which is why those are
separate commands rather than one command with a flag an alarm script could set.

Keying on the idempotency key is what lets the gate cover callers that declare nothing:
the shell reaches this egress through ``t3 <overlay> notify send``, whose audience is
fixed, and the leading segment is the naming convention every existing call site already
follows. Zero-dependency by construction (:mod:`enum` only) — ``teatree.core.modelkit``
is a ``depends_on = []`` tach node, so the classifier stays a pure function the egress,
the CLI and the tests all reach with no cycle and no Django settings.
"""

import enum

from teatree.core.modelkit.notify_policy import NotifyAudience


class DmChannel(enum.StrEnum):
    """Whether a notification interrupts the owner or waits to be read."""

    PUSH = "push"
    PULL = "pull"


#: The CLOSED allowlist of status signals that earn an interruption. Only the outage
#: class lives here: a decision the owner must make reaches them as an
#: ``ADMIN_QUESTION``, which pushes on its audience alone and needs no entry.
#:
#: Adding a slug is a deliberate act — it says this signal is worth waking someone for.
PUSH_SIGNALS: frozenset[str] = frozenset(
    {
        # The intake is holding, or a ticket sits idle with work pending.
        "intake-hold",
        # New coding and pushes wait while the CI queue is saturated; the admins hear when it starts and lifts.
        "ci-queue-hold",
        "idle-with-pending",
        # A release started although a critical workflow is broken on this box; one per release.
        "critical-workflow-broken",
        # One line a day in the admin card channel naming the cards that wait there.
        "admin-card-reminder",
        # An access a run was refused, until it is fixed: what was refused, what it stops and how to fix it.
        "access-failure",
        # The owner explicitly requests one notice when subscriptions fall back or all credentials are spent.
        "all-logins-out",
        "credential-idle",
        # A card the factory settled by recorded rules instead of asking: one line says what it did.
        "card-acted",
        # An admin tapped a button that answered nothing: one line an hour says so and where to answer.
        "card-tap-reply",
        # A person set or cleared the loop preset override: the admins hear of it once.
        "preset-change",
        # A ticket or merge request merged and its scorecard is ready for the owner.
        "scorecard",
        # The daily news scan's press review, one per scan that recorded a new article.
        "news-digest",
        # The compose stack is down and the watchdog could not bring it back up.
        "watchdog:compose-up-failed",
        # The box is unreachable, or its doctor is crashing — both need a human on it.
        "watchdog:doctor-unreachable",
        "watchdog:doctor-no-verdict",
        # The claim path is refusing new work until a human runs the pending
        # migrations — the factory is parked, not merely degraded.
        "schema_behind_code",
        # A failed cgroup probe disables the worker OOM guard while host RAM
        # continues to look healthy; one alert per inert transition.
        "self-improve:cgroup-probe-inert",
        "self-improve:ram-probe-inert",
        "self-improve:disk-probe-inert",
        # An owner question has remained undelivered despite the poster's retries.
        "self-improve:outbound-unposted",
        # A merge reached the default branch with no audit row; the owner decides whether to revert it.
        "unaudited-merge",
        # A reviewed ticket with no worktree row is held, not ignored; the owner learns the review saw no work.
        "shipping-hold",
        "architectural-review:completed",
        "architectural-review:failed",
        "architectural-review:held",
        # A preset switched; the owner is told which loops are on or off differently from what it says.
        "loop_override_standing",
        # A checkout runs no more git until a person lifts its quarantine.
        "git-quarantine",
    }
)

#: Audiences that interrupt on their own terms, whatever signal carries them: a question
#: is by definition a blocked decision, and a colleague-facing act is the receipt the
#: on-behalf discipline owes the owner.
_ALWAYS_PUSH_AUDIENCES: frozenset[NotifyAudience] = frozenset(
    {NotifyAudience.ADMIN_QUESTION, NotifyAudience.COLLEAGUE_ACTION}
)


def signal_prefixes(idempotency_key: str) -> tuple[str, ...]:
    """Every colon-delimited prefix of *idempotency_key*, shortest first."""
    if not idempotency_key:
        return ()
    segments = idempotency_key.split(":")
    return tuple(":".join(segments[: i + 1]) for i in range(len(segments)))


def signal_of(idempotency_key: str) -> str:
    """The signal a key belongs to — its leading segment, the digest's grouping key."""
    return idempotency_key.split(":", 1)[0]


def classify(*, audience: NotifyAudience, idempotency_key: str, requested_push: bool = False) -> DmChannel:
    """Whether this notification may interrupt the owner. Unregistered means PULL.

    ``requested_push`` is the one-off escape the registry structurally cannot serve.
    :data:`PUSH_SIGNALS` answers "does this RECURRING signal earn an interruption", and
    a message someone asked to be sent right now — a progress note on one merge request,
    an answer to a question — carries a key nobody could have registered in advance, so
    without this it would read as an unearned alarm. It is set by the surface a person
    or agent invokes, never by an alarm call site (which declares an audience and a key
    and nothing else), so the flood this gate closes stays closed.

    Audience still outranks it: an ``INTERNAL`` notification is not for the owner at
    all, so no request makes it an interruption.
    """
    if audience == NotifyAudience.INTERNAL:
        return DmChannel.PULL
    if requested_push or audience in _ALWAYS_PUSH_AUDIENCES:
        return DmChannel.PUSH
    if PUSH_SIGNALS.intersection(signal_prefixes(idempotency_key)):
        return DmChannel.PUSH
    return DmChannel.PULL


__all__ = ["PUSH_SIGNALS", "DmChannel", "classify", "signal_of", "signal_prefixes"]
