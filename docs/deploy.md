# Deploying an instance

[Install](install.md) takes one server from nothing to a first ticket. This page is the reference behind it: every
part, value and secret of an instance, and what each step of the installer does.

An instance is one container image on Kubernetes, 1.30 or later. `deploy/kubernetes/single-node/bootstrap.sh` prepares
one server with k3s; on a cluster of your own you apply the same manifests, which are plain Kubernetes. Every value that belongs to one instance (host names, accounts, secret
values, the registry) stays outside this repository, in the instance's own kustomization and secrets folder. The names
below are placeholders: `registry.example` for the registry, `factory.example` for the instance's host.

`dev/docker-compose.yml` is for local development only ([contributing.md](contributing.md)); it is not a way to
deploy an instance.

## The images

| Image | Built from | Holds |
|---|---|---|
| `registry.example/teatree-base:<tag>` | `deploy/image/Dockerfile.base` | the OS tools, the Python interpreters, the locked dependency environment, the agent CLIs, the `factory` user and the empty, root-owned hooks folder of the git guard |
| `registry.example/teatree:<tag>` | `deploy/image/Dockerfile` | the base plus this tree at `/src`, the project installed, and the entrypoint `deploy/image/entrypoint.sh` |

The runtime build needs the base by digest and the full revision it is built from (the header of each Dockerfile
shows the command). Every container runs the same runtime image; `FACTORY_ROLE` picks what it starts
(`teatree.deploy_roles.Role`), so an instance deploys one digest.

The repository's `publish-image` workflow builds both images on every push to main and publishes them to the GitHub
Container Registry of the repository's owner: the base under the tag `deploy/image/base-tag.sh` prints (a hash of the
files its build reads), the runtime under the full commit and as `latest`. The job summary gives the runtime digest
to deploy. Pull requests build the images and publish nothing. The `deploy-smoke` workflow starts the kit through the
single-node bootstrap for each change to it.

## The manifests

| Folder | What it adds |
|---|---|
| `deploy/kubernetes/base` | the admin pod (init, then the admin on port 8000), the worker pod, one pod per agent run (the PodTemplate `agent-run` and the admission policy that admits only the Jobs the worker's code builds), the egress proxy the run pods reach the internet through, with its allowlist ConfigMap `egress-allowlist`, the claims `control-db` (the control state: the webhook spool and the events watermark), `home` and `agent-state`, the ConfigMap `factory-config`, the accounts and the worker's Roles, people's own Secrets in the worker's secrets folder, and the network policies: deny by default, DNS, the admin's port, the worker's way to the API server's address (see Instance values), the run pods' way to the proxy |
| `deploy/kubernetes/components/egress-https` | the way out on 443 for the admin, the worker, the Slack listener and the MCP server; apart from the egress proxy's own policy, nothing else opens 443 |
| `deploy/kubernetes/components/secret-writer` | the one writer of people's own secrets, beside the admin |
| `deploy/kubernetes/components/forge-writer` | the forge writer beside the worker: the forge API writes go through it, and it alone mounts the GitHub App's key and the claim `forge-writer-state`, which keeps the record of its writes and the counts of its limits; a branch push stays in the worker, with the bot's token or the person's own; with a GitHub App it also writes the App's read-only tokens into the in-memory folder `/run/factory-github-read-token`, which the worker mounts read-only (`FACTORY_GITHUB_READ_TOKEN_FILE`) |
| `deploy/kubernetes/components/slack` | the Slack Socket Mode listener (one replica, one connection per app token). It waits for configuration and becomes Ready after publishing its receiver lock acquisition and a fresh Socket Mode heartbeat for each configured overlay. Probes can read concurrently and report unready while another receiver is acquiring the lock |
| `deploy/kubernetes/components/mcp` | the MCP server over HTTP on 8765; it starts only once `factory-config` names exactly one sign-in mode, see [the MCP server over HTTP](#the-mcp-server-over-http) |
| `deploy/kubernetes/components/postgres` | the control database's server: the StatefulSet `postgres` on `postgres:17-trixie` (`teatree.deploy_layout.DATABASE_IMAGE`) as the image's own account, a read-only root filesystem and a memory limit, its claim `postgres-data`, its Service, and two policies: only the pods whose roles read the database's URL reach port 5432, and those pods may go out to it |
| `deploy/kubernetes/components/run-database` | optional: a PostgreSQL server of its own in each run pod, for projects that declare a database. It runs `postgres:17-trixie` as uid 999 beside the run (an init container that keeps running), on the pod's loopback only, with its data in the pod and a password it draws at its start into a memory folder the run reads; it ends with the run. It sets `FACTORY_RUN_DATABASE` (the major) for the run and the roles. Without it, an instance may instead name one server every run pod reaches with `POSTGRES_HOST` (and `POSTGRES_PORT`) in the run pod template, with its login in `POSTGRES_USER` and `POSTGRES_PASSWORD` or else the test server's development login. A role reads its own environment: it leaves a declared project database to run pods only when `factory-config` names that server as well, and that value is then also the role's own Postgres address. With neither, the factory refuses the database work of such a project and names this folder |
| `deploy/kubernetes/components/webhook-receiver` | the receiver of signed forge deliveries on 8090 ([forge deliveries over HTTP](blueprint/backends-and-sync.md#forge-deliveries-over-http)), its Service, an Ingress for the host of `FACTORY_WEBHOOK_PUBLIC_URL` and a policy that admits only the ingress controller's namespace; see [the webhook receiver](#the-webhook-receiver) |
| `deploy/kubernetes/single-node` | the base in the namespace `teatree` with secret-writer, forge-writer, egress-https and postgres, four runs at once, and the instance-name replacement of the two cluster-wide admission objects |
| `deploy/kubernetes/personal` | the same for one person who works with their own forge token: no forge writer, `FACTORY_DEPLOYMENT_MODE=personal`, and no ticket opened by a loop (`FACTORY_AUTO_TICKETS=none`) |

The control database is PostgreSQL: every role that opens it reads its URL from the secret `factory-control-db-url`.
The Health page's Database part says in plain sentences how old and how large the latest readable published dump is, how large the database is, how much space its server volume has free and when its tables were last vacuumed. It leaves out what is not known, and it opens only when the backup needs attention or a storage or cleanup read fails. When the whole read fails, it says that TeaTree cannot read the state of the database, not that a backup is missing or unreadable, and still points the operator to the `db_backup` loop and the storage check because it cannot tell which one is at fault.
A missing, stale or unreadable backup directs the operator to the `db_backup` loop, and the page says which of the three it is. The writer checks the full archive before publication. Dashboard health and `t3 doctor check` read each archive with `pg_restore`, which the image must carry, and remember the result until the file changes. Dashboard health shows the most recent readable archive and reports storage and cleanup failures separately; `t3 doctor check` treats a missing free-space sample as a failure, and the page leaves it out. Deploy smoke checks the newest eligible archive. The restore rehearsal tests whether PostgreSQL can load the copy and run pending migrations.
The `postgres` component runs the server in the cluster; an instance with a server of its own builds on `base`
without it, puts that server's URL in its secrets folder and adds a policy that opens the way to it. The admin and the
worker share the claims `control-db` and `home`, so an instance runs on one node. Run pods follow the worker's node.

**Every agent runs in a run pod.** An agent run is a model driven with tools, a shell or file access. Every `claude`
child starts in a run pod too, a one-shot turn included; only a model call the process makes itself, with none of the
three (the eval judge's API call, a compaction summary), is no agent run. In every cluster role but the run pod
(`teatree.deploy_roles.in_control_plane`) the `pydantic_ai` harness, whose loop and tools run in the calling process,
takes no task run, and `t3 agent` is refused. Applying the base takes a cluster administrator and Kubernetes 1.30 or
later: its two admission objects are cluster-wide. A run pod finds its launchers (`deploy/image/agent-bin`) first on
its `PATH`, so each `t3` command runs where its route in `src/teatree/agent_sandbox/t3_routes.toml` sends it: `t3 push`
is bridged to the worker.

Each run pod, an agent's run, one of the worker's jobs or the coordinator's, asks for 1 GiB of memory and may use 4 GiB
(`deploy/kubernetes/base/podtemplate-agent-run.yaml`). On disk it asks for 2 GiB and may use 10 GiB across its home
(2 GiB at most), its `/tmp` (4 GiB at most) and its container's own layer; a pod past that limit, or a volume past
its own, is evicted alone and its run is retried as a lost one. Of the workspace a run pod mounts its own ticket's
folder, the clones behind that folder's checkouts (read-only, their git directory writable), the process tables and the
prepared test databases, and no other ticket's checkout (`teatree.agent_sandbox.own_places`); the admission policy
refuses the folders that hold every ticket's. Tickets of one repository still share that clone's git directory. teatree
registers each checkout there with a lock of its own, so a `git worktree prune` in one pod keeps the checkouts it cannot
see; to remove one by hand, use `git worktree remove -f -f`. What
outlives a run pod is that part of the workspace and the transcripts of the one conversation the run writes: `claude-projects/<session id>` on the `agent-state` claim,
mounted at the run's `~/.claude/projects`, so a retried or continuing run's new pod resumes it and no run sees
another's. The rest of the home goes with the pod. Every process a run pod starts has a core size limit of 0, so a crash writes no core
file into the checkout. The admission governor measures how many runs the host can support. Ordinary and large tasks
share the same count. The coordinator keeps its own place. The bootstrap checks that the machine can fit a single
pod above the host floor. With the `run-database`
component each run pod also holds its database server: 256 MiB asked, up to 1 GiB, and up to 10 GiB of data on
the node's disk, within a disk limit of its own (11 GiB) beside the run's.

**Large runs.** A run that builds and drives a browser (an end-to-end run that builds the change's frontend, serves
it and runs the browser tests against it) needs more than 4 GiB. Set `FACTORY_LARGE_RUN_PHASES` to the phases that need
the larger resources. For these phases the pod requests the annotated
CPU and reserves the declared memory whole (request equal to limit), so a build that outgrows it ends in its own pod
and never takes memory from the worker, the coordinator or another run. It keeps the template's 2 GiB disk request and
may use the disk `teatree/large-run-ephemeral-storage` declares: the template ships 30 GiB, which a build's caches and
scratch fit in; the build's own output stays in the checkout on the home claim, which no pod limit counts. The
admission policy admits exactly that size on a large place and the template's own size on every other place; a large
place whose size is not all declared is refused before any Job starts. Large pods count toward the same measured total as ordinary pods. A strategic-merge patch keeps the shipped disk annotation beside
the instance's own:

```yaml
configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_LARGE_RUN_PHASES=e2e
patches:
  - target:
      kind: PodTemplate
      name: agent-run
    patch: |-
      apiVersion: v1
      kind: PodTemplate
      metadata:
        name: agent-run
        annotations:
          teatree/large-run-cpu: "2"
          teatree/large-run-memory: 12Gi
```

A large run waits for its place like any run, and a pod the node cannot fit stays pending until the run gives up
waiting and the task is tried again later.

## The instance kustomization

An instance keeps one folder of its own, outside this repository:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

resources:
  - https://github.com/souliane/teatree//deploy/kubernetes/single-node?ref=<tag>

images:
  - name: teatree
    newName: registry.example/teatree
    digest: sha256:<digest>

generatorOptions:
  disableNameSuffixHash: true

configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_ALLOWED_HOSTS=factory.example
      - FACTORY_CSRF_TRUSTED_ORIGINS=https://factory.example
      - FACTORY_BOOTSTRAP_ADMIN=<forge handle>
  - name: egress-allowlist
    behavior: replace
    literals:
      - allowlist.txt=gitlab.example

replicas:
  - name: admin
    count: 0
  - name: worker
    count: 0
  - name: egress-proxy
    count: 0
```

- **Configuration** goes into `factory-config` (`behavior: merge`), never into a second ConfigMap. Both ConfigMaps
  have fixed names, so a change reaches the pods only after `kubectl rollout restart` of the deployments that read it
  (the bootstrap does this when it applies a changed configuration).
- **Another namespace:** build on `base`, list the components, set `namespace:` and copy the `replacements:` block of
  the single-node kustomization (`scripts/ci/write-kustomization.sh --namespace` writes both). Without it the
  admission binding selects the wrong namespace and the run Jobs go unchecked. The same holds for an instance that wants fewer components than
  single-node: a wrapping kustomization cannot remove a component, so it builds on `base`. The policy
  `egress-https` alone can also be removed with a `$patch: delete`.
- **Without a bot account:** build on `base` with the components the instance needs, leaving `forge-writer` out. The
  worker mounts people's own forge tokens (`factory-personal-<kind>`). A personal instance still gives its person's
  token as the instance's forge token ([Secrets](#secrets)).
- **A remote base** (a URL under `resources:`) is fetched by kustomize with git, so the server needs git.
- **Rendering:** kustomize writes a namespace onto the two cluster-scoped admission objects; the API server drops
  it. Look there first if an apply or a diff complains about them.

## Instance values

Each is one entry in the instance kustomization; the base's values are the defaults.

Settings and secrets carry the `FACTORY_` prefix. A role does not start, and `t3 doctor` fails, while its environment
still sets a name on the retired `TEATREE_` prefix; the message names each new name.

| Value | How | Default |
|---|---|---|
| image | `images:`, by digest | the placeholder `teatree` (the bootstrap refuses it) |
| replicas | `replicas:` | 1 each; start at 0, see below |
| sizes and grace period | a strategic-merge patch per container (`resources`, `terminationGracePeriodSeconds`) | the requests and limits in the base files; Kubernetes' 30 s grace period |
| image pull policy | a patch per container (`images:` cannot set it) | Kubernetes' own: `IfNotPresent` for any tag but `latest`, so an imported image is used as long as its tag stays |
| user | none: the image's `factory` account, uid and gid 1001 (`teatree.deploy_layout.IMAGE_UID`, `IMAGE_GID`) | every Deployment's pod sets `runAsNonRoot`, `runAsUser` and `runAsGroup` to that account; the run pod runs as root (`runAsUser: 0`) with four capabilities and hands the run to an unprivileged user |
| user of the database server | none: the image's `postgres` account, uid and gid 999 (`teatree.deploy_layout.DATABASE_UID`) | the StatefulSet's pod sets `runAsNonRoot`, `runAsUser`, `runAsGroup` and `fsGroup` to it; `PGDATA` is a folder below the claim's mount |
| group of the secret files and sockets | a patch of the pod's `fsGroup` | 1001, the image's group; any group works, the kubelet adds it to every container |
| API server address | the one patch below, over every policy labelled `factory-egress: api-server` (the worker's and the secret writer's) | `192.0.2.1/32`, which reaches nothing; the single-node bootstrap writes in the cluster's endpoint |
| API server port | a second operation in the same patch, on `/spec/egress/0/ports/0/port` | 6443 (k3s, kubeadm); some managed clusters need 443 |
| deployment mode | `FACTORY_DEPLOYMENT_MODE` in `factory-config` | `company`; `personal` for an instance that acts with one person's own accounts. The first init records it; a role whose setting is missing on a `personal` record, or names the other mode, refuses to start ([deployment modes](blueprint/deployment.md#deployment-modes)) |
| allowed hosts and the egress allowlist | `factory-config` and `egress-allowlist` | `localhost`; the image allows the model API hosts, the instance adds its forges and [package indexes](#package-indexes) |

The address is the one `kubectl get endpoints kubernetes -n default` shows (as a `/32`);
`scripts/ci/write-kustomization.sh --api-server <address>/32` writes the same patch:

```yaml
patches:
  - target:
      kind: NetworkPolicy
      labelSelector: factory-egress=api-server
    patch: |-
      - op: replace
        path: /spec/egress/0/to/0/ipBlock/cidr
        value: 203.0.113.7/32
```

### Package indexes

A run installs the project it works on, teatree included, through the egress proxy, which lets through only the
hosts of the two allowlists. The image's list names the model API hosts and nothing else, so the instance adds the
package index hosts its projects install from to `egress-allowlist`, one host per line (a leading dot covers every
subdomain):

| Index | Hosts |
|---|---|
| PyPI (`uv`, `pip`) | `pypi.org`, `files.pythonhosted.org` |
| npm | `registry.npmjs.org` |
| a private or mirrored index | its own host |

A dependency taken from a git repository needs that forge's host as well. Without the index hosts the proxy refuses
the connection and the install fails in the run.

## Secrets

Every role that reads secrets reads them as files under one folder, `FACTORY_SECRET_DIR=/run/factory-secrets`, one
file per secret id, read at each use. Each container mounts only the ids its role reads:
`teatree.secret_store.secret_mounts` derives that list from the readers of each registry row, and the manifests are
checked against it. Every mount is optional, so each role starts without any secret and the reader names what is
missing.

- **The instance's secrets** are keys of the Secret `factory-secrets`, which the instance creates from a folder of
  files named by secret id (the bootstrap does this from `--secrets-dir`, logging names and sizes only).
  `python -m teatree.secret_store.secret_registry` prints the ids; the `factory-user-` lines among them are
  people's own and do not belong in that folder.
- **The instance's model credential** is `factory-model-login`, the login of a subscription, or `factory-model-api-key`,
  an API key; one of them is enough. With both, runs use the subscription and turn to the key once it is spent; with
  the key alone they use it at once. Without either, the instance starts and does no work.
- **A personal instance's forge token** is its person's own, in the file where a company instance puts the bot's:
  `factory-github-bot-token` or `factory-gitlab-bot-token` in the secrets folder. The instance reads the forge with it,
  and the first init fills the commit identity from its account; booting needs nothing else. A branch push uses the
  person's own secret, which they add on their secrets page once signed in. That secret alone cannot boot an instance:
  init mounts no personal secret, and the worker waits for the commit identity.
- **People's own secrets** live in one Secret per kind, `factory-personal-<kind>`. No manifest names a person: a
  container that reads a kind mounts that kind's Secret whole, and the kubelet refreshes the files after a key is
  added, without a restart (after the kubelet's sync period). Only the secret writer changes these Secrets, and it
  only patches them, so they are created empty once (the bootstrap creates each one that is absent and never
  applies over it). The worker mounts them, and a run pod mounts no Secret. Init and the admin mount none. Only the
  worker starts agent runs: in every other role the runner refuses one and names the role
  (`teatree.deploy_roles.agent_run_refusal`).
- **The GitHub sign-in app's client secret** is the one key of the Secret `factory-sign-in`. The dashboard's Connect
  GitHub page stores it there through the secret writer, and the admin mounts it. The bootstrap creates that Secret
  empty, like the personal ones. An app made by hand puts its secret into the secrets folder instead, as
  `factory-github-oauth-client-secret` ([connecting GitHub](blueprint/operators.md#connecting-github)).
- **The control database's URL**, `factory-control-db-url`, carries the password. Init, the admin, the worker, the
  forge writer, the MCP server, the Slack listener and the receiver mount it. With the `postgres` component the
  server's password is the key `password` of the Secret `factory-postgres`, which the server's pod needs before its
  first start; `deploy/kubernetes/components/postgres/database-credentials.sh DIR` writes the password and the URL
  that names the server from one password, mode 0600, and prints neither (the bootstrap runs it). A URL file in the
  secrets folder names a server of the instance's own and wins.
- **The decision API's key**, `factory-decision-model-api-key`, and **its account**,
  `factory-decision-model-account-id`, are optional: the worker sends the key with each question it asks that model
  and puts the account in the URL. It asks only once the `decision_model` setting turns the model on; the
  `decision_model_url` and `decision_model_name` settings ship pointing at the benchmarked backend.
- Run pods mount no secret: the admission policy and the worker both refuse a template that does. Of
  `factory-config` they read `FACTORY_DEPLOYMENT_MODE` alone, so a command a run starts acts in the instance's mode.
- The bootstrap turns on k3s's encryption of Secrets at rest.

## The webhook receiver

Without the `webhook-receiver` component an instance learns of forge events by polling. With it, the forges send
signed deliveries to `https://<host>/hooks/github/` and `https://<host>/hooks/gitlab/`. The instance kustomization
adds:

```yaml
namespace: teatree

components:
  - https://github.com/souliane/teatree//deploy/kubernetes/components/webhook-receiver?ref=<tag>

configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_WEBHOOK_FORGES=github,gitlab
      - FACTORY_WEBHOOK_PUBLIC_URL=https://hooks.factory.example

patches:
  - target:
      kind: NetworkPolicy
      name: webhook-receiver
    patch: |-
      - op: replace
        path: /spec/ingress/0/from/0/namespaceSelector/matchLabels/kubernetes.io~1metadata.name
        value: <the ingress controller's namespace>
```

- **`FACTORY_WEBHOOK_PUBLIC_URL`** is the receiver's https origin, with no port and no path. Its host is the
  receiver's one public name: the component copies it into the Ingress rule, the Ingress's TLS host and the
  receiver's own `FACTORY_ALLOWED_HOSTS`, so the receiver answers that host only (any other gets 400), and
  `events github-hooks` points GitHub repository hooks at it. Set it in the kustomization that lists the component;
  the render fails while it is unset.
- **`namespace: teatree`** is needed here too: a component listed in the instance kustomization does not take the
  namespace that single-node sets.
- **`FACTORY_WEBHOOK_FORGES`** names the forges served, comma-separated; unset, every delivery answers 404.
- **TLS** ends at the ingress controller, with the Secret `webhook-receiver-tls` in the instance's namespace, which
  the instance creates (or has a certificate controller create). The Ingress uses the cluster's default class; a
  patch that adds `spec.ingressClassName` picks another. Only the `/hooks/` paths are routed.
- **The network policy** admits port 8090 only from the namespace the patch names. Unpatched, it names
  `replace-with-the-ingress-controller-namespace`, so nothing reaches the receiver. Its only ways out are the base's
  DNS rule and the `postgres` component's way to the database: it stores each delivery as a row (in the spool on the
  `control-db` claim while the database refuses), and the worker reacts.
- **Secrets**, keys of `factory-secrets`: `factory-github-app-webhook-secret` (the App's deliveries),
  `factory-github-hook-webhook-secret` (repository and organization hooks; the admin reads it too, to create them)
  and `factory-gitlab-hook-signing-key` (the GitLab project hooks' signing key). Only the receiver mounts the first
  and the last. A delivery whose secret is not mounted is refused (401).
- **The pod** runs on the admin's node (it shares the claims), with a read-only root filesystem, an in-memory
  `/tmp`, no API token and no gunicorn control socket.

Checked only by rendering the manifests, not on a cluster:

- The single-node bootstrap turns traefik off, so a server it sets up has no ingress controller; the instance
  installs one.
- A controller on the host network reaches the receiver from the node's address, which a namespace selector does
  not match; such an instance needs a rule of its own.
- Certificate issuance, the controller's body size limit against GitHub's deliveries of up to 25 MiB, the receiver
  starting with a read-only root filesystem, and a delivery end to end through an ingress.

## The MCP server over HTTP

The `mcp` component serves the plugin's MCP server on port 8765 of the Service `mcp`. The kit sets no sign-in: the
instance names exactly one mode in `factory-config`, and the server refuses to start with neither, both, or half a
provider, naming the settings ([over HTTPS, signed in as yourself](plugins.md#over-https-signed-in-as-yourself)):

```yaml
configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_MCP_OIDC_ISSUER=https://id.example.org/realms/factory
      - FACTORY_MCP_OIDC_AUDIENCE=teatree-mcp
```

- **An OpenID Connect provider**: `FACTORY_MCP_OIDC_ISSUER` is the provider's issuer URL exactly as its discovery
  document names it (https), `FACTORY_MCP_OIDC_AUDIENCE` the audience its tokens carry for this server.
  `FACTORY_MCP_OIDC_DOMAIN_CLAIM` optionally names the signed claim that carries a person's email domain, which the
  sign-up domain (`self_signup_email_domain`, off by default) is matched against. The server reads the provider's
  public keys only, so it mounts no secret for it. It reaches the provider over 443 through `egress-https`; a provider
  inside the cluster needs a policy of the instance's own.
- **Google's Identity-Aware Proxy**: `FACTORY_MCP_IAP_AUDIENCE` is the MCP backend's audience on the load balancer
  (`/projects/<number>/global/backendServices/<id>`).

The way in is the instance's own: an Ingress (or the load balancer) for its host name, TLS ending there, and a patch of
the `mcp` network policy that admits the ingress controller, as for [the webhook receiver](#the-webhook-receiver).
Unpatched, the policy admits only pods of the instance's namespace. Only `/mcp` and `/healthz` need routing.

For a Python installation, use `teatree[google]` for the Google Secret Manager writer or for the token broker
that issues credentials for Google Pub/Sub (`teatree.google_tokens`): leases of at most an hour, and only for service
accounts of the projects `FACTORY_GOOGLE_PROJECTS` names. The factory image already includes this extra. OpenID Connect,
Identity-Aware Proxy and the cluster's own Secrets work without it.

HTTPS GitHub approvals use the worker's existing task queue and forge writer socket. The GitHub account
credential is read by the writer when it handles the approval.

The MCP server, forge writer, and dashboard read personal GitLab approval grants from the optional
`factory-personal-gitlab-consent` Secret projected into `FACTORY_SECRET_DIR`. When a grant used by MCP needs renewal,
the dashboard renews it through the secret writer. Retry after the new access token reaches the MCP projection.
The dashboard asks for authorization when the refresh grant is missing, expired, or revoked.

Every other Google part is optional and off until the instance names it: the Pub/Sub subscription for forge events
(`gitlab_events_subscription`, empty: polling or the webhook receiver), the Google projects whose service
accounts the factory may impersonate (`FACTORY_GOOGLE_PROJECTS`, none by default), and Secret Manager as the secret writer's
store (`FACTORY_SECRET_WRITER_BACKEND=google`, with `FACTORY_SECRET_PROJECT`, which `FACTORY_GOOGLE_PROJECTS` must
also list for the writer's own service account, and the region `FACTORY_SECRET_REPLICA_LOCATION`; the default store is
the cluster's own Secrets).

## One server with k3s

```bash
sudo deploy/kubernetes/single-node/bootstrap.sh --dry-run \
    --image registry.example/teatree@sha256:<digest> \
    --secrets-dir /path/to/instance-secrets --instance-dir /path/to/instance
```

The same command without `--dry-run` does it. The script asks nothing and prints no secret value; a second run with
the same inputs changes nothing. `bootstrap.sh --help` lists the inputs and shows the k3s release it pins. In order:

1. Checks the host: Linux on amd64 or arm64, root, at least 4 GB of memory and 40 GB free under `/var/lib`. Once the
   instance is rendered (step 7), it checks whether the memory above that floor fits an ordinary pod and, if
   requested, a large pod. The governor adjusts how many can run at once.
2. Loads `br_netfilter` (k3s loads the other modules it needs itself) and sets the two bridge sysctls and `fs.inotify.max_user_instances` (raised to
   512, never lowered), now and in files under `/etc` for the next boot.
3. Reuses a k3s that is already there, as it is. Otherwise it writes `/etc/rancher/k3s/config.yaml` first (Secrets
   encrypted, kubeconfig mode 0600, traefik and servicelb off; `--allow-swap` and `--node-label` add to it), installs
   the pinned release with that release's installer (its checksum is printed and recorded), checks the binary
   against the release's checksum file, and only then starts k3s.
4. Reads the iptables backend, lists the ports other stacks publish on 127.0.0.1, and prints the two firewall rules
   for the pod network (`--ufw` adds them).
5. Copies the kubeconfig to `~/.kube/k3s.yaml` of the user who ran sudo, mode 0600. `kubectl` reads it with
   `KUBECONFIG=~/.kube/k3s.yaml`.
6. Pulls the image, or imports `--image-archive` with `k3s ctr` (an image already present under that name is not
   imported again: give a new build a new tag).
7. Renders the instance kustomization once and refuses unless every container runs `--image` (the database's
   server runs `postgres:17-trixie`). Where a policy still names the placeholder API server address, writes in the
   cluster's endpoint when it is one IPv4 address on port 6443, and warns otherwise. Creates the namespace. With the `postgres` component, writes the database's
   password and URL once under `/var/lib/teatree-bootstrap/control-database` (mode 0600; a password the cluster
   already holds is kept) and applies `factory-postgres`. Then creates `factory-secrets` (with that URL unless the
   secrets folder has its own) and the empty per-kind Secrets, and applies the network policies, the configuration
   and the workloads, each only when it differs. Waits for the rollouts and prints the `kubectl port-forward` line
   for the admin.

What one real install on a server already running Docker showed:

- The k3s server takes about 640 MB of memory; CoreDNS, local-path and metrics-server about 40 MB together. Docker
  and its containers were left untouched. Swap on that host did not stop the kubelet, so `--allow-swap` stays off by
  default.
- k3s sets `net.ipv4.conf.all.route_localnet` to 1 (and two conntrack timeouts). With it, a service another stack
  publishes on 127.0.0.1 is protected only by a DROP rule for outside traffic to 127.0.0.0/8; the bootstrap prints
  what it finds.
- The API server (6443) and the kubelet (10250) listen on every interface. Only the firewall keeps them from
  outside, and an interface the host trusts as a whole (a private network, for example) still reaches them. The two
  ufw rules open just those two ports from the pod network.
- k3s installs the Gateway API CRDs through a Helm job of its own; nothing uses them, and they are left as they are.
- The installer does not link `ctr` when another `ctr` is already on the host: `k3s ctr` always works.

## The first start

- **Start at zero.** local-path creates a claim's volume when the first pod uses it, and an admin that starts on
  empty claims runs init on them: a new signing key and a fresh database. Apply with every replica at 0, put any data
  in place, then raise the replicas (one line each in `replicas:`).
- **Init** runs before the admin at each rollout: it creates the signing key and the run signing key when they are
  absent, migrates the database forward,
  registers the first admin named by `FACTORY_BOOTSTRAP_ADMIN`, gives the merge pool to the only active admin when that
  admin does not hold it, checks the secrets, then prepares the agent home. Once a different admin exists the
  first-admin step is refused with a warning and init goes on; remove the variable after the first start, since the
  merge-pool step runs on every boot without it.
- **Commit identity.** The worker stops until `factory_commit_identity` holds one; the admin, Slack listener and MCP
  warn and start without it, committing as the person git names. Boot fills it from the
  account behind the instance's forge token (`factory-gitlab-bot-token`, else `factory-github-bot-token`), on GitHub
  with the account's no-reply address. Init fills it, and the worker does for a token stored later. An instance with
  no forge token at all, such as the deploy smoke's, sets it with `config_setting set` from an init container of its
  own. A company instance refuses the merge pool account as the identity; a personal one commits as its person.
- **The agent home needs the network.** Two of its steps fetch skills (the mandated skills and the declared skill
  sources). On Kubernetes init exits 75 when the agent-home stage fails, and Kubernetes starts it again, so an
  instance whose policies block those hosts never boots. Keep `egress-https`, write a policy that opens the skill
  hosts, or seed the home claim. Outside Kubernetes the admin starts anyway and the worker refuses.
- **A copy of an existing home** is used as it is: init keeps an existing signing key and run signing key and runs the
  agent-home stage again. Copy it into the claim while the replicas are at 0 (a short-lived pod that mounts the
  claim), then raise the replicas. An existing PostgreSQL control database is a dump restored with `db_restore`, and
  init applies only the migrations it lacks; an existing SQLite one is carried.
- **Reaching the admin:** `kubectl port-forward -n teatree service/admin 8000:8000`, then `http://localhost:8000/`.
  The first sign-in is a link: `kubectl exec -it -n teatree deploy/admin -c admin -- t3 teatree operators invite
  <handle>` links the first admin, and `operators sign-in-link` in the same place prints a path to append to that
  address, good once and for two minutes.
  An ingress is the instance's choice; set `FACTORY_ALLOWED_HOSTS` and `FACTORY_CSRF_TRUSTED_ORIGINS` to its host.
  Where it ends https, `FACTORY_TRUST_FORWARDED_PROTO=1` too: the instance then takes its own address to be the https
  one, which signing in with a forge needs. Set it only behind a proxy that writes `X-Forwarded-Proto` itself.
- **After the first apply** read the admission policy's `status.typeChecking`: the PodTemplate and the Job come from
  different schemas, so a type-check warning there is possible (a warning, not a denial).
- **The image and the kit manifests go together.** The admission policy and the worker's code agree on the variables a
  run Job carries (`FACTORY_AGENT_SESSION` among them); an image applied without its manifests, or the reverse, has
  every run Job refused.
- The admin and the egress proxy are probed by their TCP port only.

## What holds today

- **A lost run's folder stays.** When a run ends, its runner hands its folder under `runs` on the `agent-state` claim
  back to the account the worker runs as; the worker reads the job's result there and removes the folder at its first
  task claim an hour later. A run whose pod died before its runner finished (evicted, past its deadline, out of memory) leaves its folder
  owned by root: remove those with a short-lived pod that mounts the claim.
- **A conversation's transcripts stay until it goes quiet.** The worker mounts `claude-projects` and, on its artifact
  pass and under disk pressure, deletes the files of a conversation quiet for 30 days that no unfinished task, no
  pending owner question and no planning answer still waiting to be applied would resume; a later resume of it then
  starts a fresh conversation. Its emptied folders stay.
- **Disk the pods do not bound.** A pod's disk limit does not reach a claim. The `agent-state` claim requests 1 GiB,
  which the default class of a single k3s server does not enforce: its transcripts are bounded only by that 30-day
  retention. On the home claim the checkouts keep
  their dependencies and build output (`.venv`, `node_modules`, `.nx`, `.angular`, and `dist` where git ignores it
  whole) until the artifact sweep finds them idle two days or the ticket ends; a ticket's folder and its `.t3-cache`
  (the env caches and the end-to-end evidence already posted) go with its last checkout; the worker's copy of each
  forge repository goes after a week without a push. An abandoned ticket's work that never landed stays until
  `workspace salvage`. The worker's own `/tmp`, where review checkouts go, is 10 GiB: past it the worker pod is
  evicted and restarted.
- **Core files on a piping host.** The kernel does not apply the run pods' core size limit when the host's
  `kernel.core_pattern` hands cores to a program (apport, systemd-coredump): that program decides what is kept.
- **Container images.** Nothing in the factory removes an image: kubelet's image garbage collection removes images no
  container uses once the disk is 85% full, and an image built on the host with Docker also stays in Docker's store.
- **The shared workspace is untrusted.** Run pods write the `workspace` part of the home claim, which the worker
  reads. In every cluster role but the run pod, every git a role's own code starts runs contained: a key outside the
  allowlist in the checkout's configuration refuses the command, the keys it names run nothing, no hook of the
  repository's own runs: a role's commit or merge runs them in a run pod first and records the tree they judged, and
  anything else that would skip one is refused. A role does not install, build, migrate, serve, test or clean up a
  checkout either: that work is refused there and done by a run in its pod. Once git exits its
  configuration is read
  again, and git itself reads a private copy of what was judged; a key that appeared meanwhile stops the caller and quarantines the checkout, tells the owner, and holds it
  until `t3 doctor git-quarantine-clear` finds the key gone. Init, the admin and, with run pods, the worker find the
  guarded wrapper first on `PATH` for the git other tools start. Without the setting, a role's git runs with no
  fsmonitor and no repository hooks except on a commit, merge, pull or push. The forge writer and the webhook receiver
  see an empty folder in its place. Nothing yet refuses to follow a symbolic
  link a run leaves in the workspace.
- **A project's database lives in its run pods.** With the `run-database` component, `t3 <overlay> run tests` gives the
  checkout the run pod's database address and login. When the checkout's pytest loads the Django database options, the
  runner restores its test database and each xdist worker's copy from one DSLR snapshot of the migrated reference,
  built once per fingerprint of the migrations (the committed dump restored, the newer migrations applied); a reference
  that cannot be built refuses the run with its cause. Name the tests and give xdist an explicit worker count.
  A crashed worker fails the run because its replacement would have no restored database. Plain pytest runs
  with the caller's test arguments and restores nothing. Provisioning skips the import, post-DB steps and password reset for these
  projects and reports that choice. A quality tool handed directly to the run pod is refused.
  Each isolated server starts empty. A checked archive of the migrated reference on the workspace volume lets the
  next pod seed its own local DSLR snapshot without replaying migrations. Without the component, a run pod whose env
  names a shared server (`POSTGRES_HOST`) takes the server's advisory lock on its ticket's
  test databases, restores a distinct database family for each invocation and drops it through the same session.
  Database reclaim handles abandoned copies when their ticket becomes idle. With neither, that work is refused with what is missing. Redis and the
  other services and containers a project declares in its own files are not started in run pods.
- **The database server** starts as uid 999 on a read-only root filesystem, and its policies hold on a cluster that
  enforces them: only the roles that read its URL reach it.
- **Checked by rendering only, not on a cluster:** the run pods' own database server starting before the run, the run
  waiting for it and the Job ending with the run.
- **The MCP server's OpenID Connect mode is checked against an in-process provider only:** a real provider's discovery
  document, key rotation and token claims, and the plugin's token command against it, are not exercised by the tests.
- **Not covered yet:** more than one node.

## Rollback

`bootstrap.sh --uninstall --instance-dir /path/to/instance` prints what it would remove; with `--yes` it removes it:

- the instance's namespace, **with its claims and their data** (the database server's, the control state and the
  home): copy them first;
- the two cluster-wide admission objects;
- k3s, only when this script installed it (`k3s-uninstall.sh`, which also removes `/var/lib/rancher/k3s`);
- the files it wrote under `/etc`, the kubeconfig copy, the database's password and URL it kept, and the ufw rules it
  added. The kernel modules and sysctl
  values stay in force until the next reboot.

A k3s that was there before the bootstrap is left in place.
