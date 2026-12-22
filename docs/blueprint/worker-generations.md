# BLUEPRINT Appendix — Immutable worker generations

Detail behind  §4 (the `WorkerGeneration` row) and the admission-gate family around it. A runtime process started from a `teatree-factory:<sha>` image carries `FACTORY_GENERATION=<sha>` (`teatree/generation.py`); `""` is a legacy or dev process started from a source checkout, and it keeps every pre-generation behaviour.

## Registry and admission

- `WorkerGeneration` is the registry of which generation's code is live: `starting → active → draining → retired`, plus `failed`. The worker registers and activates its own generation through `hand_over` once it holds every worker lock, which proves the generation it replaces is gone: that generation is retired when it was draining and failed when it was still active. `hand_over` activates only a `starting` row, never a failed or retired one.
- A generation-tagged worker refuses a failed or retired registry row before starting its loop, naming the short SHA and state with a nonzero management-command exit. A draining row keeps running; boot never retries a failed row. An unmarked legacy worker needs neither a generation marker nor a registry read.
- Before migration creates the generation registry, boot and claim admission treat an error naming that exact missing table as unregistered. Locked, corrupt, permission, missing-column and unrelated-table errors propagate. The claim path's stranded-drain check follows the same narrow rule; other admission checks and the claim fence still run.
- Both claim paths stamp `Task.claimed_generation`. A generation whose own row is draining, retired or failed is refused by `claim_admission_block_reason` with its short sha named.
- `begin_drain` advances the quiesce fence in the same transaction, so a claim racing the drain rolls back exactly as it does for `worker_quiescing`; a drain that loses a race joins the one in progress, and joining a drain already in force is a plain read that takes no row lock.
- `drain_worker(generation=<sha>)` waits on that generation's stamped claims only and never writes `worker_quiescing`; `t3 worker drain --generation <sha>` drains one generation. The drain exits 0 drained, 2 refused, 3 when claimed tasks outlast the grace (`grace-exceeded:` on stdout) and 5 when the database stopped it (`could-not-run:` on stdout); the codes are defined in `teatree/cli/worker.py`.
- A draining, retired or failed own generation is a `drain_block_reason`, like `worker_quiescing`: each of its in-flight runs interrupts itself at its next heartbeat and parks PENDING with its session id, so the drain ends in about one heartbeat and the next generation resumes the conversation. The `--drain-timeout` (default 600 s) only bounds a run that cannot checkpoint.

## Deploys hand running work over

Retrying `worker_handover prepare` for the same starting candidate keeps the original drain deadline, claimed task list and migration baseline. A preparation from an earlier drain cannot be reused.

- A SIGTERM (a container stop) parks every run in progress with its session id before the worker exits, waiting at most `CHECKPOINT_GRACE_SECONDS`. A SIGINT or second SIGTERM ends the wait. `t3 worker stop` drains first and sends SIGINT. The [worker pod's termination grace](https://github.com/souliane/teatree/blob/main/deploy/kubernetes/base/worker.yaml) covers one heartbeat beyond the checkpoint grace.
- The worker pod's probes require a fresh heartbeat from a worker holding the lock in that pod's PID namespace. Overlapping pods can read the same health files.
- A rollout keeps the predecessor worker pod serving while its successor boots (`maxSurge` of one, `maxUnavailable` of zero). The successor stands by for the worker locks (`FACTORY_WORKER_STANDBY_SECONDS`, longer than the stop grace). Once it runs, the predecessor is told to yield its locks (`SIGUSR1`: its runs park, as on a stop), and the successor takes them and retires the predecessor; a successor that never gets ready has the predecessor take them back (`SIGUSR2`). Every change to the worker goes through [one driver](https://github.com/souliane/teatree/blob/main/deploy/kubernetes/worker_rollout.sh): the upgrade's apply, its restore of a rejected release (which hands the locks back to the restored pod) and the single-node bootstrap's apply and configuration restart. After the change, the driver hands over whenever the serving pod's replica set is not the deployment's current revision, so a successor left waiting by an interrupted upgrade gets the locks on the retry. The upgrade script runs `worker_handover prepare` first, so the serving generation stops claiming and records its running tasks, and `worker_handover reinstate` if the rollout is rejected. The Slack listener's successor waits for the receiver lock the same way, so one connection serves at a time.
- A driven claim stamped with a retired or failed generation is orphaned at once (`displaced_generation_claim_q`, the one reader of those states in the sweeps): the boot sweep re-queues it under the re-offer budget, the stall check and the executing-owner guard of a lapsed lease, with no refusal from the phase's iteration cap (the deploy cut the run, not the work; a claim whose re-queue budget is spent is failed `lease_expired` and says so), and `retire_stale_reviews` leaves such a review to that sweep. An in-session claim sets no drive marker and is never taken.

## Stranded drains

- The claim path — never the read path — re-opens a generation whose drain passed its `drain_deadline` with no successor serving (`WorkerGeneration.objects.reopen_stranded_drain`).
- A `starting` successor still inside its lease (ten minutes past the later of that deadline and its own start) keeps the drain closed; an expired one is marked failed.
- The check is a plain read when there is nothing to heal, so a claim poll takes only the locks of the claim transaction.

## No code moves in place

An image generation never moves its own code: it changes by roll to a new image, and the doctor's runtime-clone drift check passes.

## The image

- An immutable generation is an image whose baked tree (at `/src`) carries `org.opencontainers.image.revision=<sha>` and `FACTORY_GENERATION=<sha>`. The image comes from `deploy/image/Dockerfile`, built on `deploy/image/Dockerfile.base`; the build refuses a revision that is not a full commit.

## The baked tree

- An image build stamps the baked root with `.teatree-generation` (the commit sha); `teatree.path_helpers.PathHelpers.is_baked_generation_root` recognises it, so `find_project_root` and the agent-home stage's `find_main_clone` resolve a baked tree without a `.git`, while a checkout still needs one. The marker counts only when it names the running `FACTORY_GENERATION`. The control-DB guard (`teatree.paths.resolve_data_dir`) accepts the same marker, under the same condition, as proof of the primary tree,; a bare `git archive` extract, an empty `.git` or a `git init` scratch with no commit resolves no canonical DB, while an explicit private `XDG_DATA_HOME` still does.
- `runner_prefix` runs an overlay's `manage.py` inside a baked tree with the image's own interpreter instead of `uv run`, which would try to create a `.venv` in the read-only tree.
- Init migrates before the agent-home stage, which reads the config table. With `FACTORY_GENERATION` set, the entrypoint's init skips the clone refresh, the constraints export, every `uv` install and `prek install`.
