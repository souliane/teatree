# BLUEPRINT Appendix — Adaptive admission governor and machine pressure

Detail behind  §5.6 ("Adaptive admission governor"). Every dispatcher uses the measured shared count; legacy fixed concurrency settings no longer size admission.

A pending task holds its five-minute admission only while it is due (`not_before` is empty or past); the admission write refuses a row held into the future, so a hold written after the walk read its candidates is not admitted. A checkout-fence park clears the admission stamp, so the task is still not admitted when its retry becomes due; usage-window and route-failure parks preserve the stamp for the cycle-time timeline and the five-minute re-admit guard. A checkout-fence park that frees room schedules a new admission walk after commit. Other future parks free their lane's room while parked but wait for the periodic drain to walk admission. The walk admits due pending tasks not yet admitted only when the ticket has no held Worktree row, except a finished task holder with no recorded owner that checkout acquisition can self-heal. Releasing a holder schedules the walk after commit, including for never-parked siblings; holder-scoped checkout parks are re-armed at once. A due park retains the usual five-minute duplicate-dispatch guard. The cheap-lane released-admission warning excludes future parked rows. The periodic drain uses the same held-ticket filter, so an unknown-overlay failure on a held ticket is deferred until its hold releases or lapses.

Every task a loop creates unattended is admitted outside the measured shared count: a full shared count never holds
one, and the lane has no setting and no kill switch; a periodic duty books the one place of its own (below). The members are the
phases the loops declare (`MiniLoop.periodic_phases`: architectural review, backlog sweep, dogfood smoke, news scan, docs
refresh, triage assessment), the escalation composer (every origin of it is
automation: the pending-PR scanner, intake, the self-review disposition and the held-card sweep), and a review-phase
task on a reviewer-role ticket (`loop_lane_q` and `in_loop_lane`, one definition for the query and for a single row).
A review of the factory's own merge request on an author ticket, a short description and every ordinary ticket phase
(planning, coding, testing) share measured capacity. Loop-lane rows rank right after the owner's own message, a review of an own merge request behind the others. The lane
skips only the run count: a frozen, paused or drained admission, the guard brakes, a recorded peril and a memory, disk
or inode line at or under its danger line refuse it, and the CPU hold narrows nothing in it. The danger lines are read
again at every loop admission booking and at every start, so a line crossed during a burst holds the rest of it, and an admitted
loop task is refused its start while a line stands at its danger line.
A loop row never takes a follow-up admission from a finished parent.
A pending periodic task not admitted that has waited **24 hours** is retired as superseded with its wait and freshness
window in the reason. Its loop can queue a fresh run on its next due scan. A live pending admission and a claimed run are
kept; reviews retain their merge-request-state relevance rule. Paused or drained admission retires nothing.
Each registered loop duty (`core/modelkit/loop_run_registry.py` `LOOP_RUN_DUTIES`) books one run place of its own,
apart from the work places: a periodic run never waits behind ticket or review work, and work never waits behind a
loop run. The registry supplies `MiniLoop.periodic_phases`, the queue a task goes to and the place count, so a new
duty needs no setting. A second run of a duty waits for that duty's place only (`LoopPlace.book` books under the
duty's lock, one seated row per duty). The ship loop records its duty on the rubric work it creates (`Task.loop_duty`);
backlog grouping and triage share the backlog loop's place. A drain, pause, quota hold, recorded peril or a crossed
danger line still holds a periodic run, and direct model turns of a loop (`t3 dream tick`, the eval run) take the
same place through the loop run scope.
An admission is not a thread, and the shared executor pool is sized to the shared count. Periodic rows go to the
`periodic` queue and the other loop-lane rows to their own queue (stored as `colleague_review`); the worker runs one
executor per job waiting or running on each, re-read on every supervisor poll, and the tick drain serves both when no
worker runs. A claim by the loop (`tasks claim`, the orchestration plan) judges a review by its ticket, so a full
shared count never refuses it either. Staged reviews and cards take work places at claim; periodic rows never compete
for one (`RunPool.can_claim`).
A periodic task that waited twelve hours scores 250 instead of 100; a loop-lane one scores 650, above a colleague's
review, so a waiting architectural review is not held behind every review.
The worker measures one count for ordinary and large task runs. `FACTORY_LARGE_RUN_PHASES` chooses
pod resources. A larger pod competes for the same measured capacity as an ordinary pod.
At four measured places and above, the worker keeps one for short commands and probes. Both admission
and lease allocation deduct it through `RunPlaces.task_count`. Expedited tickets go first. From three
remaining places on, one is held for expedited work (`EXPEDITED_SEAT_FROM`).
The database booking UPDATE enforces the measured total and ordinary occupancy, all counted without
the loop lane.
Among shared-bound work, expedited work sorts first and is admitted on the next eligible walk when there is room for a run. A ticket is expedited while its due date has come and its work is not finished (`core/modelkit/due_date.due_now_q`, the one predicate the claim order, the held place and the board read, for ordering only; overruling a not-wanted verdict or a close hold and the merge waiver need an admin's expedite, see `Ticket.admin_expedited`): expediting writes today as a `due:YYYY-MM-DD` label on its forge issue and ending it takes every due label up to today off (`core/issue_writes/due_date_write.expedite`, which records each change), so the mark ends by itself when the ticket merges or is ignored. A ticket keyed on a merge request takes the date of the tickets that merge request was shipped for.


## The governor

**Measured admission.** `core/admission/measured_admission.py` owns one count from
CPU busy deltas, PSI (with the kernel's avg10/avg60/avg300 trend), available memory,
swap-in/out rates and `statvfs` of the configured workspace volume. Every line is a
physical limit of the machine or a measured per-task step, never the metric's own recent
p95: CPU busy at `1 - 1/cores`; PSI at 100% or rising (`avg10 > avg60 > avg300`) at or above
`RISING_FLOOR_PERCENT` (20% for a `some` line, 2% for a `full` line); RAM
kept free for one reserve (the larger of the largest measured fall and memory per core) plus
memory per core for each run to add; disk and inodes (what a non-root user may still use, so the filesystem's reserve
for root is already out of them) above a floor plus p95 growth per task per run to add; the
floor is one allocation unit, never less than one ticket workspace (1 GiB, 40,000 inodes:
`MINIMUM_FREE_BYTES`, `MINIMUM_FREE_INODES`), so a nearly full volume with no measured growth
admits nothing. Peril (RAM below the reserve, disk at the floor plus one run, PSI at 100%,
a rising memory stall while paging) lowers the count by one per settle interval and admits
nothing new. Saturation (busy CPU, rising PSI, RAM or disk short for the runs to add)
stops growth, never raises the count and keeps at most running + 2; freed room goes to expedited work first. Free RAM
past that line but short of a reserve per run to add lets the count grow, and holds it where
growth would not raise it. Otherwise
the count rises by up to `ADMISSION_STEP` (4) runs per settle interval, up to running + 5. A cold start
grows one run at a time, up to running + 2. `EMERGENCY_SEAT_CAP` bounds growth. Missing observations
provide one nominal place. A fresh peril blocks new work. The owner's
conversation (the coordinating phase) takes a run pod of its own and no shared run: the booking and the occupancy the count is
judged against both leave it out (`core/managers_admission.py` `SeatedApart`); it still needs that place free at claim, like every run. A process with no run limit of its own (the Slack listener, the admin container) decides nothing: it admits against the worker's fresh persisted count, and holds one nominal run only when no fresh count exists. Task latency and completion are
reported, never a hold. In a cluster each agent run is a pod of its own, so the worker container's memory limit is not
a capacity line there (`LinuxSampler.runs_in_pods`): the node's memory is, beside the worker's own memory stalls and
kills for memory. Missing/stale evidence holds admission at one nominal run;
persisted consumers read zero once it expires. Both WIP lanes, interactive
dispatch and resume use this same count; intake counts open tickets against its own budget. Existing token/account/spend policy remains
authoritative. Worker status, WIP show and the doctor occupancy check expose count,
bound, reserved runs, the holding line and metric sources/ages. Legacy load watermarks
remain available for diagnostics, not as a second machine-admission policy.

**A probe that raises.** When the admission probe itself raises, every lane is refused with `admission unmeasured (probe raised <ErrorType>)`, never as a measured bound, and the same words reach the attempt row, `worker status` and the dashboard card. The refusal opens the `admission_unmeasured:headless` health row, which names the error type and its innermost source line. The held task stays PENDING with no retry delay, so the next drain offers it again once the probe reads.


**Two stores count the live sub-agent population, and each has one job.** The DB row (`InteractiveDispatch`) arbitrates ADMISSION against the ceiling; the per-session dispatch ledger (`<session>.agents` minus `<session>.agents-stopped`, written by `hooks/scripts/dispatch_ledger.py`) arbitrates the RESUME count, because it survives a control-DB outage. Both key on the one `DISPATCH_TOOLS` set (`Agent`, `Task`), so they count the same dispatches; a dispatch the ledger cannot record (no agent id) is reported as a `DIVERGENCE` on stderr, never resolved silently, and no count comparison runs at admission because a 12-way fan-out admits every `PreToolUse` before any `PostToolUse` records.

When several machine components halt together, `load` and `memory` share one precedence rank: the largest normalised value names the refusal, and equal values retain the original order. Quota and metered causes still outrank both machine causes.

## Seeing a starved lane

The idle-worker alert groups overdue tasks by ticket and explains the wait. Its ticket links open the issue or the
latest recorded pull request. Tasks with neither link are counted together with their reasons.


A busy lane never excuses a starving one. Three surfaces read the one lane partition (`managers_admission.lane_membership_q`, reached as `TaskQuerySet.in_lane` over `modelkit.phases.ADMISSION_LANES`: expensive, review, retiring, answering, architectural review, maintenance; an unregistered phase lands in expensive).

- **Stall alarm.** `core/factory/queue_stall.read_queue_stalls` returns one `QueueStall` per lane whose oldest PENDING row is older than the window (`FACTORY_QUEUE_STALL_MINUTES`, default 30) while that lane holds no live-lease claim and no real attempt started in the window on a task of that lane. A CLAIMED row whose lease lapsed is not progress, and neither is a usage-limit park. A row still parked into the future is not starved by its lane: it counts only while no claim or real attempt moves anywhere in the box, so a paused row in an idle lane beside a busy one stays quiet while a queue parked wholesale (a usage window, unreadable skill pins) still alarms. `t3 doctor check` prints one FAIL per stalled lane naming it, and the `dispatch_gap` detector files one report per lane under the dedup key `dispatch_gap::<lane>`.
- **Admission span.** `agent_admission_verdict` records the decision the lanes reached. When the governor admits but every lane refuses (`AgentAdmission.refusal_of_every_lane`), and no guard brake (shed or halt) is on, the span carries `admit=false`, the cause `lane-ceiling` and the expensive lane's `<lane> lane occupancy N at/over the <lane> ceiling M` reason, one allowlisted template with the lane pinned by a backreference; a free lane still records `admit=true`, and a guard brake records the governor's own decision. The doctor's stall FAIL quotes that reason. The `pressure_incident` detector skips `lane-ceiling` spans: a full lane is capacity, not pressure, and the stall alarm owns it.
- **Pending rows.** `t3 worker status` reads every PENDING row in admission order (`core/factory/pending_waits.read_pending_waits`) with its age, lane and why it still waits: a guard brake refusing its claim, `seated, awaiting a runner`, the live lane denial or `admissible: the next walk admits it`, or `not claimable now (parked, or its checkout is held)`. Text mode prints a one-line summary (the count and the oldest row) plus the `STALE` lines; the per-row detail is in `--json`. A row that has waited three drain ticks (`3 x DRAIN_INTERVAL_SECONDS`, a code constant), counted from its creation or from the moment its park lifted, prints a `STALE` line, oldest first, capped at ten; a row still parked into the future is never stale. `--json` carries `pending` (up to 50 rows of `task`, `phase`, `lane`, `age_minutes`, `reason`, `stale`), and `null` when the read failed, never an empty list. Stale rows do not change the exit code, which stays driven by loop health.

## Machine pressure on the host

**Machine pressure is read from `/proc` and the cgroup, each signal in its own scope.** `/proc/meminfo` and `/proc/loadavg` are host-wide inside every container, so the governor reads them directly and no feed carries them between processes. The host load average is judged against the HOST's cores (`MachineSignal.load_cores`, `os.cpu_count()`), while `cores` stays the CPUs the process can use for sizing. Memory is the host's `MemAvailable`, capped by the process's own cgroup headroom only when that cgroup is large enough to host an agent (`RamHeadroom.box_watermark_mib`): a small admin or webhooks container is never gated on its own budget, and the worker's reading carries its cgroup cap (`memory_cap_gb`). An unreadable `/proc/meminfo` is an unknown reading (`ram_available_gb is None`), never a cgroup number, and `memory_hold_reason` names it (`available memory unknown`). Swap and kernel memory pressure are not brakes: load and available memory already cover a thrashing box.

## A busy CI queue

**A CI that waits past twenty minutes for its first job holds new pushes, never reviews.** The own merge request
listing already reads each head's CI: GitLab's head pipeline with its status and creation time, GitHub's checks with
their check suite's creation time (`core/modelkit/ci_queue.queued_since`, `SATURATED_AFTER`). Each head still waiting
past twenty minutes is a warning health row, refreshed while it waits (`core/factory/ci_queue_hold.settle`). While a
fresh one is open, new coding, debugging and shipping tasks do not start (`ci_queue_denial`, composed with the yield
brake in `yield_gate.start_brake_denial` at every start check); reviews and planning go on. An admin is told once
when the hold starts and once when it lifts. A head whose CI could not be read is an information row and holds
nothing. A row that no listing refreshes for twenty minutes resolves, so a merged request holds nothing.

## Leaderless process groups

**Leaderless process groups — the load nobody owns and nothing reaps.** The governor above throttles on `os.getloadavg`, and load average counts *runnable* threads rather than CPU — so a process group whose leader has exited steals admitted capacity while reading healthy on every per-process metric. A leaderless group left by a dead run, mostly sleeping, can hold capacity for days. `core/cleanup/orphan_process_groups.py` is the reader — leader gone, oldest member past `ORPHAN_GROUP_MIN_AGE_HOURS` (**6**), and still burning (a runnable member, or a sustained rate over 0.05 cores; a single instantaneous sample is a coin flip on a group that is mostly in `S`). It reads through `core/cleanup/process_table.py`, the one process-table seam, and the two tables are NOT interchangeable: this venue's `/proc` numbers pids this process may signal, while `/host-proc` numbers them in the host's namespace where the same integer names a different process here — those are report-only, partitioned off the venue scan by `NSpid` so a container process visible in both is never counted twice. Two surfaces consume it: `_check_orphaned_process_groups` (an advisory `t3 doctor check` WARN beside `_check_box_occupancy`, which sees this surplus and cannot explain it) and `t3 tool reap-orphan-groups`, dry-run by default, SIGTERM only, refusing a non-signalable group, `pgid <= 1`, its own group or an ancestor's, and any member matching the never-reap list. Reaping stays an explicit operator action rather than a loop lever.

## Started pull request priority

Admission order is the admin's own message, then the fix of one of the factory's own merge requests (a debugging
task on a ticket with a live pull request, or on a ticket keyed on a merge request the fix ledger holds), then expedited work,
then the tasks of a ticket whose work has started. Waiting GitLab issues use the verified board position first.
At equal positions, the earliest due date goes first, followed by undated issues. Repository order breaks the
remaining ties between placed issues. The scanner records these fields before it schedules planning. Among
started work of equal score, the earliest due date goes first: a merge request takes the earliest date of the
tickets it was shipped for (`queue_order.DueDate.of_tasks`), so the review of the change closing the most urgent
issue is claimed first.

GitLab discovery and sync share one complete snapshot of the intake projects. Each project's assigned-issue listing
supplies board positions across all assignees. Each factory identity's listing must agree with the board on issue
identity, assignees and due dates. Failed or inconsistent reads report an error, defer GitLab intake and preserve stored
positions. A verified sync updates positions for issues assigned exclusively to factory accounts and clears the
positions of tickets that left the overlay's assignment list. GitLab reads run outside the write transaction.
Sync skips snapshots older than the last verified snapshot. Detail refresh shares the publication
lock and uses the same revision sequence, so an older detail or board response cannot replace a newer due date.
A failed detail read marks the due date unknown: the date read before stays stored but leaves the order, and the
ticket drawer says "due date unknown" until the next read succeeds (`queue_order.DueDate`).
Intake accepts work from the latest verified board snapshot and releases superseded provisional claims.

A ticket has started once its state is past
its starting states (not started, scoped, work started), it has a recorded plan, or it has a live pull request; a
task outside the expensive lane (review, maintenance, answering) counts as started, and a nit follow-up never does, so it keeps the rank its -1000 priority gives it.
The first planning of a ticket an admin started from a terminal or asked for in a message to the coordinator (`StartSource.TERMINAL`, `StartSource.ADMIN_MESSAGE`) counts as started and scores 400, so it is admitted ahead of coding (350 with a live pull request, 100 otherwise) and behind reviews and expedited work.
A ticket whose only planning attempt failed is still new. The shared admission score places a ticket with a live pull request above unstarted work in its lane: 350 for a writing phase versus 100 for ordinary continuing work, and 900 versus 600 in the review lane. A new planning task waiting at least 24 hours rises from 0 to 150, ahead of lower-priority work that has not started either; started work still goes first. A ticket is new until it records a plan: planning on a ticket that was sent back to its start and already has a plan scores as continuing work. The 200-point expedite part remains additive, while every review stage still exceeds an expedited writing stage. The same score orders due claims and pending-task visibility, including parked rows. Within equal scores, started pull requests use the ticket’s earliest current `Task.admitted_at`, falling back to its first transition and then to its pull request’s creation stamp, oldest first. The pull request creation stamp bounds a renewed admission that is later than the pull request; clearing an admission can lose the original admission time. Task-row age breaks remaining ties. The score is the sum of two named annotations, `ADMISSION_PRIORITY_ALIAS` (the expedite part) and `ADMISSION_STAGE_ALIAS`, so `t3 <overlay> tasks list --json` carries `admission_priority`, `admission_stage` and `admission_score` per row and the table shows `score (priority+stage)` for each PENDING row. The `PullRequest` ledger defines live as neither merged nor closed, and the same clock drives the start-to-merged signal.

The score has a priority part and a stage part, with no continuous aging or unblocking part beyond the 24-hour planning step. No running agent is preempted, checkpointed or requeued for a newer task: the machine brake refuses new expensive, architectural-review and maintenance admissions, while the cheap, review, retiring and answering lanes run through it, so a review waits on no coding run.

A teardown job runs on its own queue (`teardown`), served by one executor outside the shared count, so a teardown backlog never delays a task, ship, provision or push job and never waits behind them. Teardown spends no tokens, so the token and yield-collapse brakes leave its executor running. No job on the `default,cheap` executors carries a priority: they claim a due delayed job before any immediate one, because `run_after` sorts before `enqueued_at`, then immediate jobs in arrival order. With no live worker, the in-process drain tries the coordinator and colleague-review queues first and rotates the first turn among the other queues of `HEADLESS_TASK_QUEUES`.

Live pull request rows set the started-work admission stage and feed the merge-brake diagnosis. Task claims accept pending tasks or expired claims only when their `not_before` deadline is due, and the admission write requires the same due deadline; lane ceilings and machine pressure bound admissions. The merge brake gates new issue intake.

The tickets loop rechecks pending tasks older than 24 hours. A per-task timestamp in `Ticket.extra['last_validated_at']` bounds checks to once per day without a migration. The scanner walks past already-stamped rows, checks at most 50 unstamped tasks, and starts no further checks after its 10-second tick budget. It reads the issue, recorded target branch, and branch-content verdict; plan currency is checked only for coding tasks on a ticket at `PLAN_RECORDED`, where the FSM applies that gate. A changed or unreadable premise is appended to the task reason and ticket context. A closed issue or already-landed branch supersedes a coding task; later phases retain their pending task and receive a note. A stale coding plan queues a fresh planning task. Unreadable external evidence never cancels work. The cycle-time page reports the median and maximum wait from a completed phase's last attempt to the next phase's admission, including the current age of a pending next phase.

A checkout park retries after at most 30 minutes, however often it repeats; from the third identical park with no known holder, one health row names the halt. A daily scanner retries the checkout fence for pending writing tasks without admitting an agent. When the fence passes, it re-arms the task and clears the halt; a stamped task that is no longer pending or has been superseded also clears its stale halt. A known holder's release continues to re-arm its own parked tasks immediately.

The dead-worktree scanner classifies registry rows on an hourly cadence and records one durable health row per kept disposition; the render phase reads those rows without running another git probe. An unreadable memory sample holds provision and self-improve admission with a named unknown reason.

## In-flight follow-ups

`core/admission_in_flight.py` runs at the top of every admission walk, before the ranked walk. A follow-up of work already running takes the room its finished parent freed, so it never waits behind new work. A continuation is a due `PENDING` row not yet admitted that meets all of these conditions:

- its `parent_task` is `COMPLETED`, never `FAILED`;
- the parent's last attempt ended within `KEEP_SEAT_WINDOW` (30 minutes), unless the ticket has started (`admission_priority.started_ticket_q`: past its plan, with one recorded, or with a live pull request);
- its phase is not the owner's coordinating phase;
- no other task of its ticket is admitted and live.

On a pod worker, a continuation takes a measured task place and respects the expedited reservation. The coordinator and loop lanes count only against the emergency bound. If a smaller measurement leaves ordinary bookings in the expedited place, an arriving expedited task returns excess pending bookings to the queue. Running tasks keep their leases.

The booking refuses a continuation:

- while a peril is recorded;
- while a guard brake holds (`claim_denied_reason(seated=True)`: pause, claim block, token pressure);
- while any measured capacity line (host memory, cgroup memory, disk bytes, inodes) is at or under its danger line, or memory is unmeasured;
- when a ticket that has not started has made more than `MAX_IMMEDIATE_HOPS` (6) consecutive starts, each within that 30-minute window of its creation;
- when live admissions reach `live_seat_cap()` or all measured task places are taken. Booking a
  continuation requires room before dispatch, so queued follow-ups cannot raise the next measurement.


A refused follow-up stays in the ranked walk, whose rank and measured bound are unchanged. New tickets, loop-created rows and parentless rows are never continuations, and they queue exactly as before.

## Shared pytest worker slots

**Shared pytest worker slots.** `quality.pytest_resource_contract.WorkerSlotPool` holds one cross-process file lock per xdist worker under `FACTORY_PYTEST_WORKER_POOL_ROOT/pytest-worker-slots`; without the dedicated variable, it uses `loop_registry_dir()` as the root. Participants coordinate a single capacity in `capacity.lock`, growing it to the largest observed CPU allowance times `TOTAL_TEST_WORKERS_PER_CORE` so a smaller container can use every free slot. The factor is 1. The governor's per-agent value and any explicit `-n` are requests, not grants. A distributed controller acquires slots in `pytest_sessionstart` before xdist starts nodes, then reduces `config.option.tx` and `numprocesses` to the granted count. A multiplied `--tx N*spec` leases all N workers; collection and non-distributed runs take no slot. A creatable shared root is created; an unreadable or corrupt capacity file is rebuilt from the participant's capacity under the root lock; a root or slot that cannot be created, opened or locked refuses startup with its path. An exhausted pool logs its path, capacity and holder and waits; a partial grant prints `granted N of M`. Closing the lock descriptors at pytest teardown or process death returns slots. A live parent lease is inherited by a nested pytest run. CI uses `/tmp` as its job-local shared root, while production containers use the host bind mount. An explicit FULL verdict from `dev/test-affected.sh` carries `--teatree-selected-full`; bare unsharded whole-tree calls fail before collection. Direct local package-directory selections above 1,200 recorded test seconds, or without coverage in an existing durations file, fail before collection. A missing durations file keeps the path-only guard for mutation copies; CI and declared curated runs retain their existing routes.

If a pytest controller is SIGKILLed, its locks release immediately while orphaned xdist workers may continue briefly.

**Answering admission.** Answering work shares the measured count and durable booking with every other phase. Executors serve both task queues. Token brakes and claim blocks retain their authority. The first-reply target remains 60 seconds.

## Box-global load settings

The brake and resume factors are global ConfigSetting values. Writes accept finite values from 0.5 to 6.0 per core; the live reader keeps the shipped 2.0/1.5 pair if the stored pair loses its hysteresis or cannot be read. These values remain diagnostic compatibility inputs. Worker/WIP status and the doctor occupancy check report the measured danger lines; dispatch does not reinstate a fixed load-per-core brake. The shed setting may go down to 0.5, so an operator can stop new expensive starts before the 0.7 degrade band during a burst; 1.0 still collapses SHED into HALT.
