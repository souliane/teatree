# Security

teatree is archived and gets no more fixes, security fixes included, and its pinned dependencies stay at the versions of
the last commit. Don't run it where that matters. This page describes what the code does, for whoever reads or forks it.

## What an instance trusts

- **The people registered as its admins.** They approve starts and merges, and they change settings.
- **The code it is built from**, which includes the overlay packages installed with it.
- **Not the agents.** A run works in its own pod without the database, without the secret store and without a credential
  that can push. The worker checks what a run returns and does the push, the comment or the merge itself.

The rest of this page covers the credential scan and the calls that take values from an overlay. Who may sign in and what
an admin may do is in [operators](blueprint/operators.md); every refusal is listed in [gates](gates.md).

## Credential scan

`gitleaks` and the publish gates keep credential values off the forge and out of posted text:

- **Commit:** the pre-commit hook scans the staged diff, and CI scans the whole tree (`.pre-commit-config.yaml`,
  `.github/workflows/ci.yml`).
- **Push:** the commits the remote does not hold are scanned before they leave, by the worker with the image's own
  rules and by every other `push_branch` caller with the rules of the remote default branch
  (`src/teatree/agent_sandbox/credential_scan.py`).
- **Posted text:** a hook refuses a command that would publish or print a credential value, and the factory's own
  writers scan merge request and message text before sending it.

Each refusal and its waiver is a row of [gates.md](gates.md).

## Overlays are trusted code

Overlays are **trusted Python packages installed with the factory**.
They are dependencies of the factory's own tree, and `uv sync` puts
them in the factory image with everything else.
Code that runs inside an overlay has the same privilege level as the
factory process.

Overlay hooks supply executable code and commands. Argument parsing prevents
implicit shell interpretation; it does not make an untrusted overlay safe to install.

## Subprocess calls that consume overlay-supplied values

### Tool commands use argument vectors

**Source:** `src/teatree/core/management/commands/tool.py::Command.run`

`MetadataHooks.get_tool_commands()` returns a list of `ToolCommand`
dicts. Each dict may contain a `command` string. The `tool run`
management command parses it with `shlex.split()`, appends the extra arguments
as separate list elements and calls `run_streamed(argv, env=env)`.

Pipes, redirects and glob characters have no implicit shell meaning on this
path. An overlay can deliberately select a shell executable and its arguments;
that remains privileged overlay code. The command removes `VIRTUAL_ENV` from
the child environment so the caller's active environment does not redirect it.

### `shell=False` with overlay-provided argument lists

The following hooks return `list[str]` values that the factory passes as
the `args` parameter to `subprocess.run()` or `subprocess.Popen()`
(no shell interpretation):

| Hook | Return type | Consuming command |
|---|---|---|
| `RuntimeHooks.run_commands()` | `dict[str, list[str]]` | `run backend`, `run build-frontend`, `run tests`, `worktree start` |
| `RuntimeHooks.test_command()` | `list[str]` | `run tests` |
| `RuntimeHooks.lint_command()` | `list[str]` | `run lint` |
| `ProvisioningHooks.services_config()` | `dict[str, ServiceSpec]` | `run backend`, `worktree start` (reads `start_command`) |
| `OverlayBase.get_provision_steps()` | `list[ProvisionStep]` | `worktree provision` (calls `step.callable()`) |
| `ProvisioningHooks.post_db_steps()` | `list[ProvisionStep]` | `worktree provision` |
| `RuntimeHooks.pre_run_steps()` | `list[ProvisionStep]` | `worktree start` / `worktree provision` |
| `ProvisioningHooks.cleanup_steps()` | `list[ProvisionStep]` | `workspace clean-all` |
| `ProvisioningHooks.reset_passwords_command()` | `ProvisionStep \| None` | `worktree provision` |
| `ProvisioningHooks.env_extra()` | `dict[str, str]` | Injected into subprocess `env` for run/lifecycle commands |
| `ProvisioningHooks.envrc_lines()` | `list[str]` | Written to `.envrc` in the worktree directory |

`ProvisionStep.callable` is an arbitrary `Callable[[], None]` — the
overlay can do anything it wants inside that callback.

### Environment variables

`ProvisioningHooks.env_extra()` returns a dict merged into `os.environ`
before spawning service processes.  A malicious overlay could inject
`LD_PRELOAD`, `PATH`, or similar variables.  This is acceptable
because the overlay already has full code-execution capability through
provision steps and tool commands.

## The contract

Overlay authors **must**:

1. Return well-formed commands. `get_tool_commands()` strings must parse into
   the intended executable and arguments with `shlex.split()`.
2. Return safe argument lists.  Hooks that return `list[str]` values
   should contain only literal arguments, not unsanitised user input.
3. Treat `ProvisionStep.callable` as privileged code.  It runs with
   the user's full permissions and no sandbox.
4. Keep `overlay.env_extra()` values to what the service actually needs.
   Do not inject variables that alter the behaviour of unrelated
   processes.

The factory parses tool strings into argument vectors and forwards list-valued
commands without implicit shell evaluation. It does not restrict what a trusted
overlay's executable or Python callback can do.

## Recommendations for overlay authors

- Prefer `list[str]` commands over shell strings wherever possible.
  The `overlay.run_commands()` and `overlay.test_command()` hooks already
  expect lists.
- If a tool requires a shell for pipelines or redirects, select that executable
  explicitly and keep its script static. Ordinary tool strings do not enable a shell.
- Never incorporate end-user input (ticket descriptions, branch
  names, MR titles) into command strings without explicit escaping
  via `shlex.quote()`.
- If a provision step needs to run a subprocess internally, use
  `subprocess.run([...], check=True)` (list form, no shell) whenever
  practical.
