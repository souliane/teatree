# Local stacks on a product checkout

What runs when a backend test or a worktree stack starts on a product checkout, and who stops it.
The rule itself (never run a project's own compose test harness; backend tests go through `t3 teatree run tests`) is in
[the development guide](blueprint/agent-guide-testing.md#a-projects-own-test-harness-is-not-the-way-in).

## Why a project's own test harness is not used

`t3 teatree run tests` runs against the stack `t3 teatree worktree start` provisioned, under the factory's own compose
project name, so `clean-all` and teardown find it. A project's own compose test harness starts other containers with a
database of its own:

- **It can leave its services running.** `run --rm` removes the one-off container only.
- **Its project name can collide.** Where the project is named after the directory, two checkouts of one repository
  share one database.
- **It bypasses the generated override** (`docker-compose.override.yml`) the overlay writes into each worktree.

Each worktree stack has its own services and publishes none of them on a fixed host port, so stacks don't collide.

## Stop, down and teardown are three different things

| Tier | What survives |
|---|---|
| `docker compose stop` | the containers and every volume attached to them |
| `Worktree.stop_services` | the database, the checkout and `extra`; a later `start_services` is a fast resume |
| `t3 <overlay> worktree teardown` | nothing: the containers and volumes, the database, the worktree, the branch and the row go |

`docker compose down` without `-v` leaves an anonymous database volume dangling. To keep a test database, use `stop`.

## Auditing what is up

```bash
# every compose stack, its state and the checkout it came from
docker ps -a --filter 'label=com.docker.compose.project' \
  --format '{{.Label "com.docker.compose.project"}}\t{{.State}}\t{{.Label "com.docker.compose.project.working_dir"}}' \
  | sort -u

t3 teatree workspace clean-all --dry-run    # the full sweep, previewed
```

## Cleaning up a stack that was left running

```bash
docker compose -p <project> stop             # keeps its database
docker compose -p <project> down --volumes   # removes its database too
t3 teatree workspace clean-all               # the stacks teatree started
```
