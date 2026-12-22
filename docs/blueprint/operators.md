# BLUEPRINT Appendix — Operators, sign-in and per-person grants

Detail behind §4 ("Operator identity"). The bot does the writes the factory owns. For approvals
in a person's name, GitLab uses their OAuth grant and GitHub uses their account through the forge writer.

## Who may reach the dashboard

- Staff sign in to Django admin. Collaborators sign in to the dashboard, where the dashboard access policy applies to each request. `OperatorLoginRequiredMiddleware` (`core/middleware.py`) redirects an anonymous caller to `/login/?next=…`, or answers `401` plus `HX-Redirect` for an HTMX request. Sessions and CSRF cookies on explicit ports are isolated by host and port.
- `tests/test_urls.py` pins the public login and asset routes by walking the production URLconf with anonymous requests, forwarded addresses and HTMX requests, and with an unprivileged signed-in user.

On the staff settings page, **Behaviour settings** is read-only. Its links take the operator to the same setting in
**Technical settings**, where the existing edit and confirmation rules apply. See [settings](../setting-decisions.md).

## Three ways in

```mermaid
sequenceDiagram
    participant Op as Operator
    participant T3 as t3 CLI / admin UI
    participant App as Django app
    participant Forge as GitLab or GitHub
    Op->>T3: t3 admin (shell on the box)
    T3->>App: create_local_login_link(superuser)
    App-->>T3: /login/local/<key>/ (120 s, one use)
    Op->>App: open the link
    App-->>Op: staff session, link row deleted
    Op->>T3: t3 login gitlab
    T3->>App: /login/oauth/<forge>/start/
    App-->>Op: redirect with state + PKCE S256 challenge
    Op->>Forge: authorize
    Forge-->>App: /login/oauth/<forge>/callback/?code&state
    App->>Forge: exchange code + verifier, read /user
    App-->>Op: signed-in session
    Op->>T3: t3 login gitlab --approvals
    T3->>App: /login/oauth/<forge>/approvals/
    Op->>Forge: authorize write scope
    Forge-->>App: callback with code + state
    App-->>Op: consent stored as the person's own secret
```

- **No password.** `/login/` and `/admin/login/` are the forge sign-in page (`operators/forge_sign_in.py`), and the one authentication backend (`operators/password_free_backend.py`) accepts no password, so a session comes only from the two ways below. Both pages answer `200` anonymously.
- **Single-use link.** `t3 teatree operators sign-in-link` on a deployed instance, and `t3 admin` or `t3 dashboard` from a checkout with one superuser, mint a link through `core/operator_auth/operator_login.py`: a server-side session that holds only `local_link_user_id` and `local_link_next`, no Django authentication keys, so presented as a cookie it authenticates nobody. Consuming it deletes the session row, and the delete count is the single-use compare-and-swap: a replay, an expired link (120 seconds) and a link for a user who holds no dashboard role all answer `403`. A link minted with no `next`, or with one outside the request host, lands on the dashboard's index (`core/operator_auth/landing.py`); the forge sign-in page and the OAuth start take the same landing, and the site root `/` redirects there. With several superusers, the CLI opens `/login/` and carries the destination through OAuth, rather than selecting an account. The containerized CLI records the browser URL in `BROWSE_URL_FILE` with mode `0600` for the host launcher to open on the host.
- **Forge OAuth.** `t3 login gitlab`, or the buttons on the login page, start an identity-only authorization-code flow with PKCE (`S256`) and a one-use `state`, both held in the session for ten minutes and bound to the initiating user. A callback with a missing, wrong, replayed or expired state, or without the verifier, signs nobody in and exchanges nothing. A signed-in operator authorizes their own approval grant at `/login/oauth/<forge>/approvals/` or through `t3 login <forge> --approvals`. GitLab and GitHub run through the same code; what differs (addresses, scopes, how the account is read) is one description per forge, `core/operator_auth/sign_in_forges.SIGN_IN`. GitHub is asked for no scope: it tells any app a person authorized who they are. A sign-in replaces the session, and its tokens are dropped once the account is read. A refused one comes back to the sign-in page with a sentence that says why.

## Connecting GitHub

An admin opens `/dash/settings/github/` (linked from Settings) and presses **Connect GitHub**. The form takes an [app manifest](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest) to GitHub, the admin confirms the app there, and GitHub sends their browser back with a code that `core/operator_auth/github_app_setup.py` exchanges once.

- **What the app may do.** Nothing but say who signs in: no permission, no event, not public. GitHub wants a public webhook address even for a webhook that is off, so the manifest names one that never resolves.
- **Its address.** The one the page was opened at. It must be `https`, or `localhost`; anything else is refused before GitHub makes an app. Only the person's browser goes there, so a private address works. Behind a proxy that ends https, `FACTORY_TRUST_FORWARDED_PROTO=1` makes the instance read `X-Forwarded-Proto`, and `FACTORY_ALLOWED_HOSTS` names the host. The proxy passes the `Host` header on unchanged.
- **What is kept.** The client id, in `operator_oauth_apps`, and the client secret, under the entry `github/oauth-app`. The private key and the webhook secret of the same answer are dropped. The secret writer stores the client secret in the Kubernetes Secret `factory-sign-in`, apart from `factory-secrets`, on which it has no right. The dashboard serves its own copy for ten minutes, by when the mounted file shows it. Before the page shows its button, it has the writer make that change as a dry run: with the Secret missing, the right missing or no writer, the page says so and what to do, and nobody is sent to GitHub.
- **Whose account.** The person who confirmed the app is the signed-in admin, so their GitHub account becomes that admin's sign-in, known by its id. An app an organisation owns binds nobody, an account another person holds stays theirs, and an admin already known by another account's id keeps it.
- **The return.** It is accepted once, within an hour, in the session that opened the page, for the same admin and the same address.
- **Who can use a private app.** GitHub decides who may authorize an app that is not public; for one an organisation owns, that is its members. If an invited person cannot authorize it, make the app public on its GitHub page. That admits nobody by itself: an account without an invitation is still turned away.

**By hand.** Any OAuth app or GitHub App works. Give it the callback `https://<host>/login/oauth/github/callback/`, put its client secret into the secrets folder as `factory-github-oauth-client-secret` (the entry `github/oauth-app`), and set `operator_oauth_apps`:

```json
{"github": {"client_id": "Iv1.example", "client_secret_pass_key": "github/oauth-app", "redirect_uri": "https://factory.example/login/oauth/github/callback/"}}
```

A secret the Connect GitHub page stored wins over the file of the same id.

## Invitation: a first sign-in never grants rights

Who is an admin has one answer, `core/operator_auth/dashboard_roles.dashboard_role_of`: staff or the `admin` group, which the operator registry sets from an active admin row. An invitation makes every operator a superuser with no usable password; that seat says who may sign in and be messaged, never who is an admin, so an authorizer, an admin asker and the admin's personal credential pool all read the role (`tests/conformance/test_admin_role_one_home.py`). `OperatorIdentity.objects.may_authorize` accepts only an active admin's key; any name passes only while no user, active or not, exists, so a deactivated last admin or a registry without an admin authorizes nothing.

A forge account signs in through a registered identity linked to an active operator with an assigned dashboard role or superuser access. An invitation may specify the immutable forge account ID or the handle before the first sign-in. The callback binds the account ID to a handle-only invitation after verifying the handle. Later callbacks match the immutable ID, so:

- an uninvited account creates neither a user nor an identity nor a grant (`403`);
- a renamed account keeps its user and the stored handle follows the rename;
- a recycled handle held by a different forge ID is refused;
- a rename onto a handle another approved account holds is refused and changes neither row.

A sign-in only looks at the identities of its own forge. The registry keys every person as `gitlab:<handle>`, also on an instance that works on GitHub; there that name is no GitLab account, so a GitLab sign-in matches it by the account's id only.

`OperatorIdentity` also holds the person's Slack user ID (`platform="slack"`), which is how a ticket's requester becomes a Slack addressee.

## The grant

`OperatorGrant` (`core/models/operator_grant.py`) holds one row per `(user, forge)` only after separate approvals consent, and only what is not secret: the expiry, the refresh expiry, the scope and a keyed fingerprint of the stored tokens. The access and refresh tokens are the person's own secret, the entry `approval_consent_entry` names (`gitlab/user/<handle>/approval-consent`), written and read through the secret facade. On the factory that entry is the person's consent secret (`secret_registry.GITLAB_APPROVAL_CONSENT`): the secret writer stores each new value as one key of the Kubernetes Secret of its kind (`factory-personal-gitlab-consent`, named by `teatree.secret_store.secret_mounts`), or in Google Secret Manager where the instance chooses that store (`teatree.secret_writer.backends`), and the roles the registry row names mount it. No table, setting or environment variable holds the tokens, and the grant shows in the Django admin only as a read-only inline on its user (forge, scope, expiry). A venue whose overlay stores no such entry refuses approvals consent and names why.

- Identity-only scope: GitLab `read_user`, GitHub none. Separate approvals consent requests GitLab `api`, which `token_for` demands.
- The OAuth app registration is the one dict setting `operator_oauth_apps` (`{forge: {client_id, client_secret_pass_key, redirect_uri[, base_url]}}`). The client secret stays in the bootstrap secret store, named by `client_secret_pass_key`. The callback must be `/login/oauth/<forge>/callback/` on an `https` origin, or on `localhost` / `127.0.0.1`.
- `operator_access_token` reuses the stored token while it is valid for more than another minute. Once it is about to expire it first checks that this process can store a new version, then refreshes outside the row lock and stores the new tokens only if the grant has not changed: one new version per refresh (a GitLab access token lasts two hours), none while idle, never one per approval. A reader whose stored copy is not the one the row's fingerprint records (a refresh made elsewhere that its mount has not caught up with) uses the value this process stored, or answers that the consent is still syncing; it never refreshes from the older copy, whose refresh token GitLab has already replaced. A missing, expired or revoked grant names the operator's forge and the `t3 login <forge> --approvals` remedy. `OperatorGrant.token_for` requires the exact action, target and live approval consent before revealing a token for an on-behalf write.
- `t3 logout <forge> [--user <name>]` refreshes if needed, revokes at the forge, reads `/user` again and requires `401`, then marks the stored consent removed and deletes the row. A failed revoke exits `1` and keeps the row.

## Requesters and routing

- `Ticket.requested_by` is a canonical `platform:handle` key. Blank means unknown and resolves to the configured owner. The migration writes no backfill, so every pre-existing ticket stays blank.
- `Ticket.record_requester` is a compare-and-swap (`UPDATE … WHERE requested_by=''`) and a later full `save()` of a stale object cannot erase it. Forge issue sync, loop issue intake, `workspace ticket` (the forge issue's author, read before the write transaction), an unlinked GitLab MR, a Slack work message (the sender) and a work ticket filed from a conversation (inherited) each record the first requester. When an operator's assignment starts the ticket (`ticket_intake/standing_start.py`), `Ticket.record_assigner` puts that operator in place of a requester recorded from the same forge, so the person who assigned the work is asked first and the admin channel after; a requester from a chat message stays.
- `core/notify_targets.addressee_for` is the one place the fallback lives: requester, then that person's active superuser identity, then its Slack identity, else the configured owner. A known requester without a Slack identity falls back to the owner with a visible `Requester:` label, and a failed delivery to a known requester is never re-sent to the owner.
- Only the owner's own DM gets the send-proxy self-DM carve-out. A registered operator's DM passes the send-proxy decision with strict redaction, and any other recipient is denied by default. The Slack backend's `dm_only` guard admits the owner and registered operator Slack IDs only; under the deployment's owner-DM pin (`FACTORY_SLACK_OWNER_DM_ONLY`) the bot registers no operator, so it admits the owner alone.
- Inbound, the recorder, drain and answer cycle (`loop/owner_identity.py`) admit the owner and registered superuser operators; a message from anyone else is never recorded. Under the owner-DM pin the listener keeps only the configured owner's input in the owner's configured DM (`OwnerDmOnly`), before it writes anything. A reply or tap binds only when its sender is the card's addressee. A registered operator may start new work from an unbound message (the ticket records `slack:<id>` as requester). Control verbs, priority directives and live-session steering stay owner-only.

## Credential scopes

Each dispatch records the signing account, its owner and its credential kind on the attempt. Those fields govern refusals, rotation and parking even if someone changes the account while the turn runs.

- **Instance work** uses the instance’s configured accounts. On a mounted venue the registry reads the service login from `factory-model-login` and the service API key from `factory-model-api-key`. A compatible endpoint signs with its configured environment key when one is set, and otherwise reads only the registered instance entry `model/api-key`. Without a mount, the routing settings supply the instance accounts. An unreadable credential or a listing of unknown ownership stops route fallback.
- **Personal work** uses the requester’s active accounts from the dashboard secrets page. A registered administrator with a personal enrollment uses their own pool, including while its files are still mounting. A run settles personal ownership on the task before it routes, so its signing, its recording and every retry keep that pool even if the enrollment or the last login goes. An administrator without a personal enrollment can start instance work. Other registered users need their own credential before dispatch. The provider pin selects the kind. An unpinned personal run prefers a login. A harness must support the selected credential.

When a personal login is spent, another eligible login belonging to that person can take over. When all are spent the task waits until the pool’s reset. A held personal login is rechecked on the recovery cadence. A held personal API key becomes eligible after its value changes, without a billed probe. A personal key’s credit or access refusal fails the run and informs the approver.

Personal parks leave the instance window, outage preset, route availability and notifications alone. Admission books and claims work on a person's own pool, follow-ups included, through the instance's token-outage preset, spent quota and weekly pace, because that pool alone decides whether it runs; the measured host bound still applies. Credential-related route holds apply to the signing pool. Recovery releases a park when an account of the owner's pool is eligible and its credential reads from the store, without a provider probe, and the attempt, deadline and repeat count still match. The pace brake and dashboard capacity use current instance subscription readings, including the configured environment login. The dashboard reads membership published by the worker.

## Provisioning an operator

0. **The first admin.** A fresh database has no registry row, and `operators invite` needs one. `t3 teatree bootstrap_admin <forge-handle> [--slack-id <member-id>]` (or `FACTORY_BOOTSTRAP_ADMIN` and `FACTORY_BOOTSTRAP_ADMIN_SLACK_ID`) creates that row with the admin role while no admin exists, and the row holds the merge pool. It runs from a person's own terminal (`kubectl exec -it` into the pod, or a local shell) and refuses when an agent or a task calls it. Run again with the same handle, it succeeds and changes nothing but the merge pool, as at boot below. Once another admin exists, active or not, it refuses with a non-zero exit. It refuses a handle that already has a collaborator row. `operators invite <handle>` then links the row to the user who signs in: with the `gitlab` identity the registry knows a person by, a `github` one when the instance's `code_host` is `github`, and a Slack one when the row has a Slack id, which only an instance with a chat needs. It prints no secret and makes no network call. The init stage `prepare` registers the same row after `migrate` when `FACTORY_BOOTSTRAP_ADMIN` is set; a refusal there is a warning, and init goes on. On every boot, whether or not the variable is set, `prepare` then gives the merge pool to the only active admin when that admin does not hold it, taking it from the row that held it, such as a deactivated admin (`Operator.objects.give_merge_pool_to_only_admin`); with several active admins it changes nothing. Next, `t3 teatree operators invite <forge-handle>` links the row to a user and its GitLab and Slack identities. It needs the row's Slack id. Without one, set it on the row in the admin site, which `t3 admin` opens with a single-use link. The person then signs in with `t3 login gitlab`. On a company instance one admin also holds the merge pool, the merge account that approves and merges: `t3 teatree operator_role <handle> admin --by <admin> --merge-pool` names it from an admin's own terminal. Until one does, nothing can merge: init's `settle` stage says so, and the worker refuses to start with the same line. A personal instance needs none.
1. **Instance credentials.** Provision the service credentials for instance work, including work started by administrators without a personal enrollment. Check them with `t3 teatree credentials check`. [Deployment secrets](../deploy.md#secrets)
2. **Personal credentials.** Registered operators and administrators enroll their own login or API key at `/dash/me/secrets/` or through the MCP tool `secret_write`.
3. **Slack identity.** In the Django admin, open the user and add an Operator identity row with platform `slack` and the Slack member ID as the handle (`external_id` may stay blank). An admin's own Slack user token is the entry `slack/user/<handle>/token` (`secret_registry.SLACK_USER_TOKENS`); the overlay reads only the one of the admin whose Slack id it serves, and with none stored the bot acts alone; a person's own token is read only for the links they hand over (`personal_slack_token`).
4. **Over the tailnet.** `FACTORY_ALLOWED_HOSTS`, `FACTORY_CSRF_TRUSTED_ORIGINS` and `FACTORY_TRUST_FORWARDED_PROTO` open the admin to a `tailscale serve` origin.

## Acting as a person

Signed-in operators use their own forge account. The unsigned GitLab `t3 review approve` command can also take
the instance's delegated route for an admin's recorded order.

- **Who the operator is.** A tracked request binds approval to the ticket's `requested_by` identity. On an untracked
  request, the signed-in person uses their own consent. The unsigned own-account fallback requires exactly one
  operator with live consent for the target and action. The delegated route interprets admin orders through the
  instance's approval policy. Linked sign-in identities resolve to the same person through `OperatorIdentity`.
  `--forge` names the forge, defaulting to the one declared for the repo, then to GitLab. Record approval
  consent with the full merge request URL for a self-hosted forge. Consents on the public host keep their short keys.
  A bare GitLab reference uses the configured host before looking up its requester.
- **GitLab.** A verified collaborator's HTTPS approval request records consent through `authorize_on_behalf`.
  The OAuth identity must match the consent. An approval needs a review note by that identity, a clean recorded
  review linked to the requested merge request, and green required checks for its live commit. Both GitLab
  transports use the same review decision and send the checked commit's SHA.
  Publish or remove pending drafts first: approval waits if the draft list cannot be read, and an existing published
  finding qualifies without adding another comment.
- **GitHub.** The HTTPS tool asks the worker to approve the pull request. The worker verifies the caller's current
  identity and sends the approval through the existing forge writer socket. The writer uses the consenting person's
  registered GitHub account and the token they saved on `/dash/me/secrets/`.
- **Write and audit.** The approval claims the selected live consent once, including when a linked sign-in key
  recorded it. A definite refusal releases that row. The MCP server requests grant renewal from the dashboard.
  If storage is temporarily unavailable after rotation, the dashboard retries storing the returned grant.
  A missing, expired, or revoked refresh grant names the operator's authorization page.
- **Boundary.** Review-note and draft posting still use the owner credential from `read_token`; only approvals moved onto the grant. `approve-live-post` verifies the Slack approval's author and channel against the same addressee.
- **Fix replies.** State a correction as `Fixed in <short sha>.` Each commit reference must uniquely identify a pushed commit on the live merge request. Post one correction or commit-backed reply in the unresolved discussion after the reviewer’s latest feedback. In a discussion started by the replying account, the first other participant to give feedback establishes the reviewer for that thread, even if assignments change. Acknowledgements leave the turn where it is. Questions and conditional mentions of a possible fix leave the correction pending. An unreadable history or discussion holds the correction.

## Who signs a factory commit

An instance whose database stores `factory_commit_identity` ("Name <email>"; a factory boot fills a blank one from the bot's own forge account) authors and commits every commit its runs make as that identity: the bot writes, and a person reviews. One module reads and enforces it (`teatree.core.push.factory_commit_identity`): the entrypoint exports it as the git author and committer variables to every role and run pod, the processes that commit adopt it, and the sandbox's run environment takes it from the database rather than from a name it was handed: the launcher reads the stored declaration in a process that has not set Django up, and a database it cannot read refuses the run by name instead of starting it with no identity. Before `t3 push` or the fast push sends a branch, the ship step re-signs the committer of a commit a factory run wrote (its author is the factory identity) when a person's git config took part in a rebase or a merge: trees, messages, authors and dates stay. It reads only the commits the pushed branch adds, the ones no head the remote lists reaches, and rewrites that branch whichever one is checked out (`teatree.hooks.remote_holds`); a commit the remote already holds, a person's or a forge's merge commit, is never rewritten or refused, and no force is made. A new commit a person wrote is never rewritten: the push is refused with the commit, its identity, the identity every new commit must carry and the way out (have the factory make the change again, or push it from the person's own branch). A listed head this clone lacks (the remote moved since the last fetch) is fetched first, by its sha and without writing a ref, so a commit the remote already holds is never counted as new; when that fetch fails because a listed head moved or was deleted since the listing, the heads are listed once more and the new listing is what the remote holds; a remote whose heads cannot be listed or fetched refuses the push, since an empty answer would read as no new commit. A declaration that is not a name and an address, or a database the ship step cannot read, stops the push. An instance that declares none leaves git's own identity alone.

## Repository rights

Each `repos.repositories` entry requires an `actions` list. Grants apply to the pair of `forge` (`gitlab` by default, or `github`) and full `project_path`. The table refuses duplicate repository identities, missing action lists and unknown action names.

An unlisted repository is read only after the factory successfully reads the table. Listed repositories need an explicit `read` grant. To permit a write, add or update the row for that forge and path with the required action. Targeted forge searches check `read` before sending. Cross-repository lists return items from repositories the factory can read.

Set `product_workflow = true` on repositories that use product merge gates and product credential routing. The workflow setting is independent of the action list.

| Action | Permission |
| --- | --- |
| `read` | Read repository and forge data. |
| `review` | Review a merge request. |
| `comment` | Write notes, discussions and review drafts, resolve threads, and upload attachments. |
| `push_branch` | Publish branches and fleet claim refs under the applicable push rules. |
| `open_mr` | Open or edit a merge request. |
| `merge` | Merge through the applicable approval and merge gates. On a personal instance it is enough for a merge an admin ordered after the head it merges was pushed; an order for an earlier head, or one recorded by anybody but an admin, counts as none. |
| `approve` | Approve or withdraw an approval through the owner route. |
| `change_ci` | Push changes to CI definition files without the additional CI approval. |
| `write_issue` | File and edit issues and write labels or assignees. |
| `write_repository` | Use other repository-level write routes, such as triggering a pipeline. |
| `write_as_bot` | Use the factory-bot authorship route for repository work. |
| `merge_unattended` | Merge without an admin's order: the sweep, and a merge that rests on a colleague's approval alone. |
| `sweep_issues` | Include the open repository in the issue sweep. |
| `review_unasked` | Include open, ready merge requests in automatic review without a reviewer request. |

Git sends resolve the destination before sending. Branch pushes require a single destination, and a network destination must resolve to a supported forge. The CI checks cover the repository’s protected files and GitHub workflow files.

`FACTORY_PERSONAL_ACTIONS` caps the instance’s risky workflow actions (`RiskyAction`). A workflow needs both its instance permission and the repository grants for the operations it performs. The repository grants also remain subject to forge credentials, recorded approvals, and closed-project rules.

## Bot-owned pushes

Both `t3 push` and `t3 fast-push` read the branch back from the push destination. They report the push as landed only when the remote holds the exact commit the checks approved. Fast push waits for that confirmation before opening or updating a pull request.

The worker derives, at boot, the logins its own forge tokens authenticate as by forge host (`derived_forge_identities`, published to the projection the hooks read). A repository under one of those logins is bot-owned. The core pre-push hook and the factory's two push paths require the credential to authenticate as that bot and every newly pushed commit to name the bot as author and committer, including their email local parts. An unreadable identity or commit range refuses the push. The interactive command hook refuses a raw push to a bot-owned repo and directs the agent through `t3 push`. Other repository namespaces keep their existing push rules.

`t3 doctor check` reads recent GitLab push events for bot-owned repositories in the workspace and reports a human or unknown actor. A failed or saturated event read is a failed check, not a clean result. The forge APIs expose a bounded recent history, so this check detects visible past pushes; the pre-push gate is the enforcement boundary for future ones.

The legacy `GITLAB_TOKEN` bootstrap route remains available for private GitLab clones. Long-running roles with an undeclared or unreadable bot identity withhold that token at startup; container CLI dispatch refuses to use it until the identity is verified. Per-operator OAuth tokens stay in each person's own stored consent and never populate that route.

## Reference detail

### <a id="detail-dd25a0749987"></a>Requester identity, Slack identity and ticket DMs

**Operator identity ([appendix](operators.md)).** `Ticket.requested_by` stores a canonical `platform:handle` key; blank means the requester is unknown. `OperatorIdentity` binds a forge or Slack identity to a Django user, with unique platform/handle and external forge ID constraints. Requester attribution is first-write-wins and survives a later save of a stale ticket object. Existing tickets migrate with a blank requester.

Admin requests require a signed-in staff user and dashboard requests require a staff user or a person holding a
dashboard role. Explicit-port dashboard sessions and CSRF cookies are isolated by host and port. The OAuth flow,
invitation, approval authorization and revocation are described in [The grant](#the-grant) and the sign-in
sections above.

Ticket-bound bot notifications resolve the first requester to that user's registered Slack identity. A known requester without one falls back to the owner with a visible requester label; an unknown requester keeps the owner route. A failed operator delivery never retries to the owner under the same key. Registered operator DMs use the bot token and must pass the send-proxy decision; public channels remain denied by the owner-restricted bot. Only the owner's own DM receives the send-proxy self-DM carve-out.

Question replies and card taps bind to the same ticket addressee that received the card. An operator's bound answer reaches only that question; unrelated messages, priority directives, and live-session controls keep the owner-only route. App-posted replies survive the self-filter only in a pending card thread addressed to their recorded author.

A registered, active operator may start new work from an unbound Slack message. A direct message from anyone who is neither the owner nor a registered operator is never recorded, and control verbs or priority directives from registered non-owners cannot create work or steer a live session.

The review live-post authorization resolves a recorded PR to its work ticket, then verifies a fresh Slack approval against that requester's registered DM or a matching on-behalf approval by that requester. A known requester without an active login or Slack identity fails closed; a target with no recorded requester keeps the configured owner route.

Forge issue sync, loop issue intake, workspace ticket intake (the forge issue's author), unlinked GitLab MR sync, and Slack work dispatch record the first requester; a work ticket filed from a Slack conversation inherits that requester. A linked MR leaves requester attribution to the issue intake.

`ReviewVerdict` records `merge_safe`, `hold`, or typed `unverified` evidence gaps at one PR head. `ReviewHoldDisposition` stores an independent later review's cited answer to each held point, and a point whose finding carries an executed reproduction is answered only by a `counter_reproduction` (the command or test node id run at that head and the result it printed); `MergeClear` snapshots the disposition ids that released a same-head hold. An unanswered or appended point keeps the hold active (§17.4).

**Ticket DM identity.** `TicketDmThread` owns one outbound Slack DM root per ticket, with a generation incremented only after a deleted root is proven. `TicketDmPost` records each confirmed root card, note, chase, and answer reply in that generation; its channel and message timestamp pair is unique. `ThreadBinding` still maps inbound roots to tickets. A question card keeps its own mirror timestamp even when posted inside the ticket root, so button taps still address that card. An owner DM (`notify dm`, `notify send`, the MCP `notify_user`) posts at the DM's top level unless the caller names a thread, or its invoking ticket is a tracked work item, which posts in that ticket's root; a conversation row, the coordinator's standing row included, never opens a thread. The invoking ticket is the mailbox room, then `T3_TICKET_ID`, then, only for a process no dispatcher started, the deepest registered worktree holding the caller's directory. A worktree registered at or above the home directory, or one two tickets share, names no ticket. A send counts as delivered only with the Slack channel and message timestamp it reports (an idempotent repeat reports the original ones), and a SENT row without a timestamp is delivered again.

A changed checkout is decided by the writer fence: it requires a clean tree, no live checkout process or Git operation, an exclusive claimant when host process evidence is blind, a verified owned pull request for a pushed head, and a durable patch bundle for unpushed commits. A hand-off between phases of one ticket (the claimant holds the open custody tenure and every earlier tenure is a released task of that ticket) proves the ticket's own unpushed commits, which are bundled without a pull request; a pushed head still needs its owned pull request. The proof and its source are recorded in `Worktree.extra.auto_attestation` and re-read before dispatch. Unsafe or unreadable state parks the task without an owner question; a checkout park older than one hour appears in factory health and clears when the claim succeeds. The direct owner terminal attestation command remains available. Only an authenticated owner button tap can answer an action card; a typed reply leaves it pending. When the live evidence is unavailable (a busy or occupied checkout, an unreadable forge), the tick retries the answered action every five minutes and tells the owner once; after a day of waiting it refuses with a notice so the owner can ask again.
