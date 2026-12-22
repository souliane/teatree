# What starts a ticket

A person's yes starts a ticket, nearly always an admin's. The factory starts two kinds itself: the repair of a fault it
found, and its own smoke run ([below](#what-the-factory-starts-itself)).

The one gate is `start_refusal` in `src/teatree/core/models/ticket_start_record.py`: no task on a ticket is created
before its start is approved. `mint_task` and every function that creates a task directly ask it, and
`tests/conformance/test_start_gate_one_home.py` fails on a new one that does not. It fails closed: no owner grant,
`approval_dial` setting or expedite satisfies it, and there is no switch to turn it off.

What a person's yes covers without a card:

- the card-composing phase, so the card itself can be written;
- the standing Slack conversation, only for an admin's live message (read less than 30 minutes after it was sent) and
  for the continuation of a conversation task; a replayed or colleague message starts nothing;
- a reviewer or fix ticket on a merge request whose author ticket an admin approved, and the review of a colleague's
  merge request (no factory ticket authors it; `review_origin` automatic, manual or direct);
- `t3 <overlay> do` run at a terminal by a registered admin (the login matches an active admin's handle), recorded
  as that admin's approval; anyone else at a terminal is refused, and a headless run records nothing;
- the tickets an admin's Slack message to the coordinator names, through the `ticket_start` MCP tool, up to 20 a
  call. The tool refuses any session that is not the coordinator run that message reached
  (`SessionCommand.REACHED_THE_RUN`, read from the mailbox the worker bound, never from an argument), and ranks the
  sender an admin again through the `asker_level` resolver. It records `admin-slack:<slack id>:<channel>:<message ts>`
  as the approver and begins planning as `yes, start` does. The message names a ticket by its issue link,
  `owner/repo#n`, or a number that reads as exactly one ticket. One set aside after planning began is refused; an
  approved one with no task has its planning begun. An issue with no ticket yet starts from its issue link when intake
  scans its repo (`start_linked_issue`, then `start_issue`, recorded as `ADMIN_MESSAGE`); a bare number with no
  ticket behind it, and a merge request link, are refused;
- an issue an active admin labelled `standing_start_label` (empty by default, which asks for every start), the
  admins' standing yes. The latest event adding the label must name an active admin who is not the
  factory's own account; a colleague's or the factory's label, or an unreadable history, leaves the issue to its card,
  and an admin's never is kept. The one home is `src/teatree/ticket_intake/standing_start.py`, reached through the
  `start_on_standing_yes` review hook (`src/teatree/core/intake/standing_start.py`): intake lets the issue through and
  withdraws its pending card, and the approval is recorded as `STANDING_YES`,
  naming the admin who applied the label; the start-card sweep reads a held ticket's issue at most once an hour, and
  no forge read runs inside a start's transaction;
- a Renovate merge request: its reviewer ticket when its review is armed, and `<merge request>#renovate-fix` when its
  first fix round is scheduled, each recorded as `RENOVATE_LISTING` for a login listed in `renovate_author_logins`
  (empty until an admin fills it). An admin's never on either ticket is kept;
- an e2e task on a ticket whose merge request is open, since it only proves that merge request; an admin's never
  still holds it.

## What the factory starts itself

These record their own approval in the same ledger, so nobody is asked before they start:

- **A repair of a fault the factory found** (`SelfRepair.approve`, recorded as `SELF_REPAIR` by "the factory"). A ticket
  the self-improve monitor opens starts whatever the severity of the fault, one at a time: the next waits, with no card,
  until the first is finished. A ticket for an obligation the factory's own loops raised starts at once, and the ask
  ledger's dispatcher starts at most its per-tick cap of workers.
- **A smoke run** of the factory (`SMOKE_RUN`).

An admin's `never` on a repair is kept. `FACTORY_SELF_IMPROVE_ACT=off`, which the personal mode implies, switches the
repairs off: the monitor's ticket then asks for its start like any other, and what a loop raised is only recorded. What
a repair changes is tested, reviewed and merged under the same rules as any other change.

## The start card

The card is `src/teatree/core/intake/ticket_start_approval.py`. Its sweep (`ticket_start_approval.sweep`, the first
step of the recovery prelude) asks about eligible held author tickets, newest first, only while a seat is free, and closes
the issues answered never. A ticket needs a recorded work repository before it gets a start card.
If its last repository is removed, the sweep withdraws the open card. A review ticket has no card: it starts with its author ticket, or
at once on a colleague's merge request. A card that cannot be raised is undone and reported per ticket as
`start_card_not_raised` until that ticket has a card, is approved or is finished. A loop's schedule row raises no
start card: it plans nothing and stays `not_started`; the active preset decides whether its loop runs. `yes, start` on
any start card begins the work at once (the ticket and its planning task), without waiting for the next intake tick.

The check confirms a ticket is already done when the forge reports a merged closing request or the current issue
criteria are verified on the default branch of every recorded work repository. Admission and dispatch recheck
the current issue and default branches before relying on a stored default-branch verdict.
All overlays share the start-card seat. While any overlay owes a started ticket its next step, only a ticket due to
move may take a free seat. This applies to direct requests and to the sweep, including when intake is uncapped.

A typed reply is read from its own words only when it is an option's label or one word: yes, start or go; later; never,
no or close. Older intake cards also accept refine if they offered it. Any longer reply, "yes, but only after the customer confirms" or "no 2"
included, is read by a model, and what the model cannot read goes to the coordinator (the answer table below). Each card
is answered once.

## Intake

Issue intake takes only an issue assigned to the factory's bot account, in the order of the board. In `company`, an
assignment an operator made is honoured with no card (`ticket_intake/standing_start.py`, read from the issue's system
notes); otherwise the ticket keeps its start card. In `personal` (`FACTORY_DEPLOYMENT_MODE`), the factory's identity
is the person's own login, so an assignment alone is never a yes: whoever made it, the person included, the ticket
asks its start card in the person's private chat first, unless a signed-in admin presses the dashboard's "Start now",
which records the assignment as the approval. A mode that cannot be read counts as `personal` here. An issue nobody
assigned starts nothing and asks nothing.

An intake card is one per issue: decision `product_scope`, dedupe marker
`factory-start:<hash of the issue url>:<generation>`. It carries the issue link and title, the first sentence of the
description, who asked, and checks from the issue payload: age, last activity, state, a superseded, duplicate,
deprecated, wontfix or obsolete label, and an empty description (linked merge requests and the parent issue show as
not checked). Every new intake card offers `yes, start`, `not now`, `never` and `on hold`. The recommended option comes first.
For a stale issue the recommendation is `never`.

- A card is asked only while a seat is free (the slot limit less started tickets and claims); past that the issue is
  refused with no card and asked about when a seat frees, oldest first. No new intake card is raised while intake claims
  nothing (budget hold, merge brake, or a started ticket with no task queued and no open question, which moves on
  first); a started ticket due to move still takes its reserved seat.
- An unanswered card keeps its issue waiting; one dismissed without an answer is asked again as a new generation
  after a day. An answer from the approval policy or an agent is not an answer.
- If the card cannot be recorded, the issue is not claimed. Like every owner card it is worded by the card composer
  and posted at the Slack DM root, after the owner's quiet hours.

Each answer is applied once, with no write transaction open (`intake_start_gate.apply_answer_row`, the answer applier
for `factory-start:`), right after the reply is bound and again by the recovery step `apply_answered` and the
started-tickets sweep.
An answer a person gives on a card only an admin may apply (a requester answering their own ticket's card on the
dashboard inbox) is not applied: the card gets the audit line "answered by a non-admin, not applied" once and goes back
to pending, so an admin answers it with the person's answer still in its trail.

| Answer | Effect |
| --- | --- |
| `yes, start` | The answering admin is recorded as approver and acting admin, and planning begins (for an intake card, the ticket is created first). |
| `not now` | Nothing starts; it is asked again 24 hours later. |
| `never` | The ticket is ignored and never revived (intake writes a `DECLINED` marker with no ticket); an issue the admin or the factory filed is closed with "Closed by the owner; not planned.". A merge request is never closed. |
| `on hold` | Nothing starts and nothing asks again until an admin releases it: the ticket goes to `on_hold` (`t3 <overlay> ticket transition <id> release_hold` restores the state it left). A hold placed by hand (`ticket transition <id> put_on_hold --reason "..."`, or the MCP `ticket_transition` with `reason`) records why and who placed it. A release asks again on the next sweep whoever put the ticket on hold, because a new card is owed whenever the ticket left `on_hold` after its latest card was raised. On an intake card, the issue is skipped without being closed. |
| `refine` | Older intake cards that offered it only: a coordinator conversation opens in the card's thread (below). If it cannot open, or the card was never posted on Slack, a new generation is raised without `refine`. |
| any other reply | A model reads it once (`Verb.read`, through `option_reading.picked_option`, the overlay's one-shot reading) and it is applied as the option the model picks. The reading is kept on the card, so a second reader never asks the model again; a model turn that fails or waits out its cooldown keeps nothing, and the next pass reads the reply again. When the model reads none, or no model can be reached (none is configured, or its credential is refused), the reply is the admin's order (`core/answering/card_order.settle_as_order`): it goes to the coordinator in the card's thread, else to the standing coordinator, nothing is applied and nothing asks again. With no coordinator to take it, a later pass hands it over without a second model reading. |

## Earlier cards that offered refine

A `refine` answer on the newest card of an issue dispatches one `coordinating` task
(`src/teatree/ticket_intake/intake_refine_dispatch.py`, through `teatree.loop.slack_answer.orchestration.dispatch_work`),
bound to the card's Slack thread. Its brief carries the owner's reply and the proposal as fenced data and asks the
coordinator to judge whether the issue is stale, superseded, a duplicate or ready; to draft a full rewrite of the
description; to post it in the thread and ask "apply this description?" before editing anything; then to ask whether
to start.

- The row is stamped `refine_pending` in the same transaction, so a retry dispatches nothing more; while stamped,
  intake refuses the issue with `refine pending (question #n)`.
- A card thread stays open after its card is answered, closed or withdrawn: an admin's later words there go to the
  card's work or the coordinator, and a card still waiting in the thread takes the answer first. The conversation is
  not anchored on the card's ts, so the admin's next top-level DM is a conversation of its own.

- If the resident coordinator refuses a held admin message, the next attempt asks for a fresh turn in the same
  session. The worker keeps the original message ID so the reply returns to its thread. After
  `REFUSALS_BEFORE_RETIRING` refusals of that message the resident finishes its running and queued turns and
  gives up its seat, and the worker logs that decision (`agents/live_receipt.py`). The message remains
  available to the next coordinator. Each refusal records the task, message timestamp and reason in the log.

## Skipped proposals

The answered `factory-start:` row keeps the issue url, title, requester, checks, `start_skipped_at` and the marker the
skip wrote (`start_skip_marker`).

- `skipped_start_proposals()` lists them newest first. A skip whose marker the owner's answer did not write is not
  listed.
- `requeue_skipped_start(issue_url)` lifts only that marker (still `DECLINED`, still without a ticket) so the next tick
  raises a fresh card; it returns `False` and changes nothing for any other writer's marker.
- `start_issue(issue_url, approved_by=...)` is an admin's start: it creates the ticket, records the approver and
  begins planning; without an approver the ticket waits for its card. No card is asked, no slot is checked and no
  worktree is provisioned. It lifts the owner's skip first (`start_started_at`), and refuses an issue that already has
  a ticket, an issue outside the repos intake scans, and a merge request.

`t3 teatree intake_skipped` (`src/teatree/ops/management/commands/intake_skipped.py`) runs on the worker; an agent
slot is refused it:

| Verb | Effect |
| --- | --- |
| `skipped [--json]` | Lists url, title, requester, skip time and age, newest first. |
| `start URL` | Starts the issue now when a registered admin runs it at a terminal; anyone else is refused, and a headless run starts nothing the start card has not approved, and says how to start it instead. |
| `requeue URL` | Puts it back in the queue. |
| `preview` | Prints, as JSON, every issue assigned to the factory with the decision a tick would take (`takes`, `decision`, `reason`); it claims, records and writes nothing. |

Each `start` and `requeue` writes one audit line through `teatree.dash.audit.record` (`intake:start`,
`intake:requeue`, or the same with `-refused`, or `intake:start-failed`), actor `task:<FACTORY_TASK_ID>` or
`operator:<login>`.

The health page (`/dash/health/`) shows the same list as "Skipped tickets", with "Start now" and "Put back in the
queue". "Start now" starts the issue when an operator's assignment or an admin's standing-yes label covers it
(`intake_start_gate.start_ordered_issue`); otherwise it starts nothing and says why. Core reads the list through the review hooks
`skipped_start_proposals` and `start_or_requeue_skipped` (`_ReviewIntakeHooks` in `seam_default/review_facet.py`); without
them the section is hidden. Each button is a CSRF-protected POST behind the staff login and writes one audit line with
the signed-in user as actor.

## Who may answer a card

One rule decides it for a Slack reply and for the `question_answer` MCP call
(`teatree.core.answering.card_authority.card_answer_refusal`):

| Who | A question or card of a ticket | A card raised for the whole factory |
|---|---|---|
| an admin | yes | yes; on Slack in the channel or the chat the card sits in |
| the person who asked for the ticket (any of their sign-ins: forge, Slack, Google) | yes, and a card of theirs goes to their own chat when they have a Slack id | no, unless the ticket's overlay names them as its recipient |
| anyone else, or nobody registered | no | no |

A person is resolved only through an active registered forge account; anyone else answers nothing. An action card
needs its own tap on one of its buttons, in chat or on the dashboard inbox, so a typed answer never settles it. An admin's or the owner's answer is recorded on its own channel;
any other person's is recorded as `resolved_via=person`, which no owner-channel check reads as the owner's. The
signed-in person is stamped on every answer, merge and on-behalf post they trigger (`PersonAttributedModel`).

A proposed restatement waits for an admin. The chaser retires its card when the forge confirms that a merge
request for the ask's ticket or its worker's ticket is open. For a ticketless ask, an open merge request an admin
named on the ask also qualifies. The reading stays proposed until an admin answers it.

## The factory-wide card kinds

Cards raised for the whole factory go to the channel named by `admin_card_channel` when it is set; a ticket's own
card stays with the person who fed the ticket. The kinds are one table in code (`AdminCardKind` in
`teatree/types.py`), and this is the one table in the docs:

| Kind | Marker | Raised by | An admin's answer |
|---|---|---|---|
| start a ticket | `factory-start:` | the intake scan for an issue, and the start card for each held ticket with a recorded work repository (`factory-start:ticket:<ticket>:<generation>`) | yes, start begins planning; not now asks again in a day; never ignores it and closes an issue the admin or the factory filed; on hold sets it aside until an admin releases it; refine on older intake cards opens a coordinator thread; any other reply is read by a model, and what it cannot read goes to the coordinator |
| planning question | `planning:` | the planner, for a product or architecture decision the code does not settle; a ticket has one open at a time, except that a credentials, spending, posting or irreversible question is never held back, and the run lists its other open decisions with its recommended answers in the card's quoted text | the answer is added to the ticket and the planning run that asked is resumed with it |
| merge ask | `merge-ask:` | the merge scan, once a factory merge request passed its review and its critic | merge records the admin who answered as the approver and the scan merges; hold leaves it open and asks what has to change |
| dream lesson | `dream-lesson:` | a dream pass, one digest of its new lessons, each quoted whole with its evidence, its fix location, the run and merge request it names as links, and any open card on the same run or code | apply puts each lesson on the dream umbrella's waiting list for the backlog sweep to fold into an open issue; skip keeps them as memory; edit takes the admin's own wording as the rule; skip is recommended when every lesson already waits there, else apply; a reply naming no option asks again with the card built afresh from the ledger |
| preset change | `preset-change:` | the one writer of the loop preset override, when a person sets or clears it | none: it is a notice with no buttons, one per change; a scheduled transition sends none |
| spending money | `money_or_plan:` | an agent or a gate, before the factory spends money or takes a plan | the answer decides whether the spend goes ahead |
| a post in an admin's name | `public_post:` | the review request scan and any gate that would post or message someone in an admin's name | send posts it; hold sends nothing |
| deleting work | `irreversible:` | a worktree or merge gate that would delete work that exists on no remote | the answer decides whether the work is deleted |
| a credential's use | `credentials:` | an agent or gate that would widen what a credential may do | the answer decides whether the wider use is allowed |
| an architecture call | `architecture:` | an agent, a critic or a gate, for a design choice it cannot settle itself (until the admins decide whether these reach them, they do) | the answer decides the design; a coordinator may settle it first |
| a product-scope call | `product_scope:` | the triage scan and the planner, for what the product should or should not do | the answer decides the scope; outside planning a coordinator takes it first |
| a started ticket stopped | `factory-ask:` | the started-ticket sweep, when a ticket's run halted, a person cancelled a step, or a stopped or abandoned ticket's work may exist only in a checkout | rework, investigate, ignore or lift the cap for a halt, resume or ignore for a cancel. A posted card takes the recommended option after 24 hours without an answer. |

An admin's answer about a colleague's request, a held review, unfinished work, switched-off checks,
a broken release workflow or an intake refusal goes to the coordinator with the original question and choices.
For a held coordinator operation, the card's thread shows the complete operation, including multiline commands.
An admin can leave it held or let its continuation retry the exact tool call once in the same checkout.
The score reads approval for its recipe revision. Either answer on a live-post notice settles that review's notice.
Publishing still requires a separate verified approval.
