# GitLab Platform Reference

> Recipes for GitLab-specific operations. Skills reference this file via `See platforms/gitlab.md § <section>`.
>
> **In a run pod `glab` has no forge login.** Use the MCP tool, or the `t3` command where no tool exists, that
> [`deploy/image/forge-routes`](../../../deploy/image/forge-routes) names for each operation. The `glab` commands below are for a person on their own machine.

---

## Self-Hosted GitLab

TeaTree supports self-hosted GitLab instances. Set the base URL via the overlay config:

```python
# overlay_settings.py
GITLAB_URL = "https://gitlab.example.com/api/v4"
```

Or in the overlay's DB `overlays` registry row:

```json
{"my-overlay": {"gitlab_url": "https://gitlab.example.com/api/v4"}}
```

The default is `https://gitlab.com/api/v4`. All URL parsing (MR links, issue links, Slack review matching) works with any GitLab hostname.

## CLI Tool

`glab` — the GitLab CLI. Install via `brew install glab` or see [glab docs](https://gitlab.com/gitlab-org/cli).

## User Identity

### Get Authenticated User ID

When using the REST API directly (not `glab`), get the current user's ID from `/api/v4/user`:

```bash
TOKEN=$(glab config get token --host gitlab.com)
MY_ID=$(curl -s -H "PRIVATE-TOKEN: $TOKEN" "https://gitlab.com/api/v4/user" | jq '.id')
```

**Never use `members/all?search=<name>`** to look up your own user ID — search results are not ordered by relevance and may return a different user with a similar name.

## Authentication

### Token Extraction

**Preferred method** — clean output, no parsing needed:

```bash
TOKEN=$(glab config get token --host gitlab.com)
```

**Fallback** — `glab auth status -t` prints the token to **stderr** mixed with other output. Extract reliably:

```bash
TOKEN=$(glab auth status -t 2>&1 | grep -o 'glpat-[^ ]*')
```

- Always extract to a variable first — never inline in curl.
- **Never use `glab auth token`** — it outputs help text, not the token.
- Use `grep -o 'glpat-[^ ]*'` — the `Token:` prefix format varies between glab versions.
- **In Python:** shell variables are NOT inherited into heredocs. Use `os.popen("glab config get token --host gitlab.com").read().strip()` inside Python, or `export TOKEN` before the heredoc.

### Authenticated Username

```bash
glab auth status  # look for "Logged in to ... as <USERNAME>"
```

## Issues

### Fetch Issue

```bash
glab issue view <IID> -R <repo>
```

### List Issues by Label

```bash
glab api "groups/<GROUP>/issues?labels=<LABEL>&assignee_username=<USERNAME>&state=opened&per_page=100"
```

### Update Issue Labels

```bash
glab api "projects/<PROJECT_ID>/issues/<IID>" --method PUT \
  --field "add_labels=<NEW_LABEL>" \
  --field "remove_labels=<OLD_LABEL>"
```

### Update Issue Status (GraphQL)

REST API does not support issue status. Use GraphQL:

```bash
# 1. Resolve work item GID
glab api graphql --raw-field query='{
  project(fullPath: "<PROJECT_PATH>") {
    issue(iid: "<IID>") { id }
  }
}'

# 2. Update status
glab api graphql --raw-field query='mutation {
  workItemUpdate(input: {
    id: "<WORK_ITEM_GID>"
    statusWidget: { status: "<STATUS_GID>" }
  }) { errors }
}'
```

Status GIDs: `/1` = "To do", `/2` = "In progress", `/3` = "Done"

## Merge Requests

### List MRs

```bash
glab mr list --author=@me -R <repo>
```

> `glab mr list` defaults to open MRs — do not pass `--state` (removed in recent versions).

### View MR

```bash
glab mr view <IID> -R <repo>
glab mr view <IID> --output json -R <repo>  # JSON output
```

### Create MR

> On a repo whose MRs are authored under a non-owner credential, never run `glab mr create`: it writes as the owner, whom GitLab then bars from approving the MR (HTTP 401). Use `mcp__teatree__pr_create`, or `t3 <overlay> pr create <ticket-id>`; both resolve the repo's declared author.

```bash
glab mr create --title '<title>' --description '<description>' \
  --squash-before-merge --remove-source-branch --assignee @me -R <repo>
```

> Use `--description`; `glab mr create` has no `--body` flag.

### Update MR

```bash
glab mr update <IID> --title '<title>' -R <repo>
glab mr update <IID> --description '<description>' -R <repo>
```

When fixing descriptions, **preserve the full body** — read current description first with `glab mr view --output json`.

**Pass the description as an inline literal — a `$(cat …)` substitution is BLOCKED.** The pre-publish quote-scanner classifies a command by its shell CONSTRUCTS, not by what the body says, so any substitution or redirection forces a conservative scan of the whole command and refuses it — `--description "$(cat body.md)"`, and equally a `"$MR_BODY"` that a substitution filled, are both blocked on an innocuous body. Write the description out as a substitution-free quoted literal in the command itself. Same rule as [`../../rules/SKILL.md`](../../rules/SKILL.md) § "Never Pipe, Redirect, or Chain a gh/glab Publish Command", seen from the argument side rather than the trailing-pipe side.

### MR Diff

```bash
glab mr diff <IID> -R <repo>
```

### MR Commits

```bash
glab api "projects/<URL-ENCODED-PROJECT>/merge_requests/<IID>/commits"
```

### Check Approval Status

```bash
glab api "projects/<PROJECT_ID>/merge_requests/<IID>/approvals" \
 | python3 -c "import sys,json; d=json.load(sys.stdin); print('approved' if d.get('approved') else 'pending')"
```

### List MR Notes

```bash
glab api "projects/<PROJECT_ID>/merge_requests/<IID>/notes?per_page=100"
```

## CI Pipelines

### Check Pipeline Status

`t3 ci fetch-failed-tests <branch>` reads the latest pipeline’s JUnit report. An incomplete report exits with an unknown result. The repair brief for a red merge request retains identifiable failed or errored tests and records when the reported totals or malformed case data leave other results unverified.

```bash
glab ci status --branch <source_branch> -R <repo>
```

**One SHA can have MULTIPLE pipelines with DIFFERENT job sets — check all of them before declaring an MR green.** `glab ci status --branch` (and a first glance at `glab mr view`) surfaces only the LATEST pipeline for that branch. A `push` pipeline and a separate `merge_request_event` pipeline can both exist for the exact same head SHA, and the `merge_request_event` one often carries jobs the push pipeline doesn't run at all (e.g. a metadata check). A push pipeline showing all-green does NOT mean the MR is mergeable if a later `merge_request_event` pipeline for the same SHA failed. Before asserting "CI green" on any MR, list every pipeline for the head SHA and check every job in each:

```bash
glab api "projects/<URL-ENCODED-PROJECT>/pipelines?sha=<head_sha>&per_page=10"   # lists ALL pipelines for that SHA
glab api "projects/<URL-ENCODED-PROJECT>/pipelines/<pipeline_id>/jobs?per_page=100"  # every job's real status, not just the ones glab prints first
```

### Watch a Manually-Triggered Job by ID

`glab ci status --branch` only finds the latest pipeline; it misses manually-triggered stage jobs and old pipelines. When you already have a job URL (e.g., from `glab mr view`'s `head_pipeline.jobs[]`), hit the REST API directly:

```bash
TOKEN=$(glab config get token --host gitlab.com)
PROJ="<group>%2F<repo>"  # URL-encoded path
JOB=<job_id>

# Status + duration
curl -sL -H "PRIVATE-TOKEN: $TOKEN" \
  "https://gitlab.com/api/v4/projects/$PROJ/jobs/$JOB" | \
  python3 -c "import json,sys;j=json.load(sys.stdin);print(f\"{j['status']} {j.get('duration')}s\")"

# Live trace tail — test-by-test progress visible
curl -sL -H "PRIVATE-TOKEN: $TOKEN" \
  "https://gitlab.com/api/v4/projects/$PROJ/jobs/$JOB/trace" | tail -c 3000
```

Pair with `ScheduleWakeup` to poll at sensible intervals (5-10 min for multi-minute jobs) rather than tight loops.

## Code Review — Posting Comments

**`mcp__teatree__review_post_comment`, and its CLI fallback `t3 review post-comment`, publish every comment live; neither ever leaves a draft** (the built-in overlay's `live_comments` hook, `seam_default/review_facet.py`). `--live` (and the MCP tool's `live`) is accepted and changes nothing. On our own merge requests (authored by the owner or a bot `self_forge_identities` declares ours) the comment is published in every posture. On a colleague's merge request the posture decides: `present` publishes it, `afk` and `maintenance` refuse it until `t3 review authorize <repo>!<mr> --approver <user-id>` records the owner's authorization. The factory's own colleague review going on at the merge request's current head needs no authorization: it posts when the preset lets colleague reviews out, and otherwise waits with nobody asked. A refusal never falls back to a draft.

### Post Comments via CLI (Mandatory)

**Always use the `t3 review` CLI.** It handles token extraction, diff refs, position serialization, and added-line validation. Never use raw `glab api` or `curl` for review comments.

Prefer `mcp__teatree__review_post_comment` for **both** inline and MR-level comments. It takes `(repo, mr, finding, live)`, and the finding carries the CLI's `--file`/`--line` as one `anchor="path/to/file.py:LINE"` value; omit the anchor for an MR-level note. Fall back to the CLI below when the MCP server is not connected, or the tool is not offered.

```bash
# Inline comment on a specific file and line
t3 review post-comment <REPO> <MR_IID> "Comment text" --file <path/to/file> --line <line_number>

# General (non-inline) comment: omit BOTH --file and --line (one without the other is refused).
# A general note that names two or more file:line places is refused as N inline findings;
# --force-general lets one genuinely MR-wide note through.
t3 review post-comment <REPO> <MR_IID> "Comment text"

# List existing draft notes
t3 review list-draft-notes <REPO> <MR_IID>

# Delete a draft note (pre-publication, your own draft — ungated)
t3 review delete-draft-note <REPO> <MR_IID> <NOTE_ID>

# Delete a *published* discussion (colleague-visible — gated by the on-behalf pre-gate)
t3 review delete-discussion <REPO> <MR_IID> <NOTE_ID>

# Edit a note in place — works for drafts AND published notes; auto-detects which.
# The draft endpoint is tried first; on 404 it falls back to the published-notes endpoint.
t3 review update-note <REPO> <MR_IID> <NOTE_ID> "New comment body"
```

### Key Differences from `/discussions`

|  | `/discussions` | `/draft_notes` |
|---|---|---|
| Field name | `"body"` | `"note"` |
| Visibility | Immediately visible to everyone | Only visible to author until submitted |
| Endpoint | `.../discussions` | `.../draft_notes` |

### JSON Escaping for Draft Notes

When the note body contains backticks, single quotes, or other special characters, prefer **direct shell JSON** (single-quoted `--data '{...}'`) over Python `json.dumps` with embedded strings. Python's nested quoting layers (shell → Python string → JSON) are fragile and commonly mangle backticks into `""` or drop them entirely.

### Suggestion Blocks

```suggestion:-0+0
except (ObjectDoesNotExist, TypeError):
```

Use `:-N+M` to expand the range (N lines above, M lines below).

## File Uploads

```bash
TOKEN=$(glab config get token --host gitlab.com)
curl -s --request POST \
  --header "PRIVATE-TOKEN: $TOKEN" \
  --form "file=@<screenshot-path>" \
  "https://gitlab.com/api/v4/projects/<PROJECT_ID>/uploads" | jq -r '.markdown'
```

**Path format (Non-Negotiable):** Use the `.markdown` or `.url` field from the response (format: `/uploads/<hash>/<filename>`). **Never use `.full_path`** (format: `/-/project/<id>/uploads/...`) — it does NOT render in MR notes or comments.

**`glab api` cannot upload** — it has no multipart/`--form` support, so the file body must go through `curl --form` directly as shown above. (Downloading an existing upload is the reverse: a plain GET — use `glab api projects/<id>/uploads/<secret>/<filename>`, documented canonically in `skills/review/SKILL.md`.)

## Reply to Discussion

Reply to an existing MR discussion thread (e.g., after addressing review feedback).

### Pre-Flight Checks (Non-Negotiable)

Before posting replies to discussions:

1. **List all discussions** via `GET .../merge_requests/<IID>/discussions` and read each first note's `body`.
2. **Match topic to reply.** Only reply to discussions whose topic matches your reply content.
3. **Check for existing replies.** If the discussion already has a reply from the user addressing the concern, skip it.

### Post Reply

```bash
TOKEN=$(glab config get token --host gitlab.com)
curl -s -X POST "https://gitlab.com/api/v4/projects/<PROJECT_ID>/merge_requests/<IID>/discussions/<DISCUSSION_ID>/notes" \
  -H "PRIVATE-TOKEN: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"body": "Done in `<commit_sha>` — <brief description of what changed>."}'
```

**Key field:** `"body"` (not `"note"` — that's for draft notes).

## MR Notes (Comments)

### Post Note

Pass the body as a **literal** `-m` value in its own, single Bash call — never via `$(cat <path>)` or a heredoc. `glab mr note` has no `-F`/`--body-file` flag (`glab mr note --help` lists only `-m`/`--message`), so there is no substitution-free way to source the body from a file. Per `t3:rules` § "Never Pipe, Redirect, or Chain a gh/glab Publish Command", any `$(...)` construct — a plain `$(cat <path>)` just as much as a heredoc — carries a substitution marker that the leak gate's segment-walk treats as unresolvable, forcing a conservative scan even on a genuinely private repo. Verified directly against `teatree.hooks.public_visibility.gate_skips_for_visibility` with the destination mocked non-public: both `-m "$(cat <<'EOF' ... EOF)"` and a plain `-m "$(cat <path>)"` return `skip=False`; only a fully literal `-m` value returns `skip=True`. A single-quoted literal spans multiple lines fine on its own:

```bash
glab mr note <MR_NUMBER> -R <REPO_PATH> -m 'Comment body here.
A second line works directly inside the quotes.'
```

For a body too complex to embed safely as a literal argument (single quotes/backticks, markdown images), use the Python + REST API recipe below instead of `glab mr note` — it never invokes `gh`/`glab` at all, so this concern doesn't apply to it. The secret and quote-scanner gates still scan it: a python REST write to a forge URL is a publish, like a `gh`/`glab` or forge-bound `curl` write.

### Post or Update Note with Images — Always Use Python

Shell variable interpolation and `jq --arg` both escape `!` to `\!`, breaking image syntax `![alt](url)`. **Always use Python:**

```bash
TOKEN=$(glab config get token --host gitlab.com)

NOTE_ID=$(curl -s "https://gitlab.com/api/v4/projects/<PROJECT_ID>/merge_requests/<MR_IID>/notes" \
  -H "PRIVATE-TOKEN: $TOKEN" | jq '[.[] | select(.body | startswith("## Test Plan"))][0].id')

python3 << 'PYEOF'
import json, urllib.request, os
body_text = """## Test Plan
...
![screenshot](/uploads/<hash>/screenshot.png)
"""
token = os.popen("glab config get token --host gitlab.com").read().strip()
payload = json.dumps({"body": body_text}).encode()
url = "https://gitlab.com/api/v4/projects/<PROJECT_ID>/merge_requests/<MR_IID>/notes"
req = urllib.request.Request(url, data=payload, method="POST", headers={
    "PRIVATE-TOKEN": token,
    "Content-Type": "application/json",
})
resp = urllib.request.urlopen(req)
print(json.loads(resp.read())["id"])
PYEOF
```

## Position Field Reference

| Field | Value |
|---|---|
| `old_path` / `new_path` | File path relative to repo root. |
| `new_line` | Line number in the **new** version. Use for added or modified lines. |
| `old_line` | Line number in the **old** version. Use for deleted lines. |

## Known CLI Quirks

- `--state` flag removed from `glab mr list` — defaults to open MRs.
- `--output json` renamed to `-F json` in some commands.
- `glab mr create` uses `--description`, NOT `--body`.
- Variable name `status` is read-only in zsh — use `ci_state` or similar.
- `glab api --raw-field` cannot serialize nested JSON — use `curl` for complex payloads (see § Draft Notes).

## Transition Logic

Shared pattern for updating both label and status on an issue:

```bash
# 1. Update Process label
glab api "projects/<PROJECT_ID>/issues/<IID>" --method PUT \
  --field "add_labels=<NEW_LABEL>" \
  --field "remove_labels=<OLD_LABEL>"

# 2. Update issue status via GraphQL (if status GID changes)
glab api graphql --raw-field query='mutation {
  workItemUpdate(input: {
    id: "<WORK_ITEM_GID>"
    statusWidget: { status: "<STATUS_GID>" }
  }) { errors }
}'
```
