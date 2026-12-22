# Install

> **teatree is archived.** It gets no more fixes, security fixes included, and was never properly tested after its last
> refactoring. Think twice before you give it a token or a login that matters.

An instance of teatree runs on Kubernetes, because every agent runs in a pod of its own. This page sets one up on a
Linux server with [k3s](https://k3s.io), a small Kubernetes. For a cluster you already have, take the manifests of
[deploy.md](deploy.md). You work with teatree in the browser: the dashboard shows what happens, asks its questions and
takes your messages. No chat is needed.

This page takes a fresh server to a first ticket on GitHub. [deploy.md](deploy.md) has every other value and part of an
instance, for a team with a bot account, a host name of its own, GitLab, Slack or Microsoft 365.

## What you need

- **A server** with Linux on amd64 or arm64, a user with `sudo`, and nothing else important on it: 8 GB of memory (the
  installer refuses less than 4, and each agent run asks for 1 and may use 4) and 60 GB of free disk (it refuses less
  than 40 under `/var/lib`; the image is about 2 GB and is there three times while you install).
- **Git and Docker 23 or later**, to build the image. On Ubuntu 24.04:
  `sudo apt-get update && sudo apt-get install -y git docker.io docker-buildx`.
- **A GitHub repository** teatree may work on, and a
  [fine-grained token](https://github.com/settings/personal-access-tokens/new) for only that repository, with these
  repository permissions: Actions read-only; Contents, Issues and Pull requests read and write. A ticket that changes a
  file in `.github/workflows` also needs Workflows read and write.
- **Access to a model**: the token `claude setup-token` prints on your own computer for a Claude subscription, or an
  Anthropic API key.

On a server with 6 CPUs the image took about ten minutes to build and the installation four to eight.

## 1. Close the firewall

k3s listens on ports 6443 and 10250 on every network of the server, and only a firewall keeps them from the outside:

```bash
sudo ufw allow OpenSSH && sudo ufw enable
```

`OpenSSH` means port 22. If your SSH listens on another port, allow that one first (`sudo ufw allow 2222/tcp`), or you
lock yourself out. With a firewall of your provider in front, close both ports there and leave out `--ufw` in step 4.

## 2. Build the image

```bash
git clone https://github.com/souliane/teatree ~/teatree
cd ~/teatree
sudo scripts/ci/build-images.sh souliane
export IMAGE="ghcr.io/souliane/teatree:$(git rev-parse HEAD)"
sudo docker save "$IMAGE" -o ~/teatree-image.tar
```

The name looks like a registry's, but nothing is pushed: k3s takes the image from the file. Stay in this shell: the next
steps use the variables you set here.

## 3. Describe your instance

An instance is two folders of yours, outside the clone. The first holds its configuration. Put your GitHub login in the
first line:

```bash
export GITHUB_LOGIN=octocat
mkdir -p ~/teatree-instance
cat > ~/teatree-instance/kustomization.yaml <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../teatree/deploy/kubernetes/personal
images:
  - name: teatree
    newName: "${IMAGE%:*}"
    newTag: "${IMAGE##*:}"
generatorOptions:
  disableNameSuffixHash: true
configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_BOOTSTRAP_ADMIN=$GITHUB_LOGIN
  - name: egress-allowlist
    behavior: replace
    files:
      - allowlist.txt
EOF
cat > ~/teatree-instance/allowlist.txt <<'EOF'
.github.com
.githubusercontent.com
pypi.org
files.pythonhosted.org
registry.npmjs.org
EOF
```

`allowlist.txt` names the hosts an agent may reach, beside the model's own. Add what your project installs from.

The second folder holds the two secrets, one file each, named by what it is. For an API key, name the second file
`factory-model-api-key` instead:

```bash
mkdir -p -m 700 ~/teatree-secrets
read -rsp 'GitHub token: ' value && (umask 077; printf %s "$value" > ~/teatree-secrets/factory-github-bot-token); echo
read -rsp 'Claude token: ' value && (umask 077; printf %s "$value" > ~/teatree-secrets/factory-model-login); echo
unset value
```

## 4. Install

```bash
sudo deploy/kubernetes/single-node/bootstrap.sh --ufw \
    --image "$IMAGE" --image-archive ~/teatree-image.tar \
    --secrets-dir ~/teatree-secrets --instance-dir ~/teatree-instance
```

With `--dry-run` added it prints what it would do and changes nothing.

The script installs k3s and checks its checksum, creates the namespace `teatree` with its own PostgreSQL server, and waits
until everything runs. It prints no secret, and running it again with the same input changes nothing. When it is done,
`sudo rm ~/teatree-image.tar` frees the disk, and a later run with the same image leaves out `--image-archive`. The
secrets are now in the cluster, encrypted, but keep the folder: every run of the script reads it.

## 5. Tell it where to work

```bash
export KUBECONFIG=~/.kube/k3s.yaml
t3() { kubectl exec -it -n teatree deploy/admin -c admin -- t3 "$@"; }

t3 teatree config_setting set overlays '{"t3-teatree": {"code_host": "github"}}'
t3 teatree config_setting set repos '{"repositories": {"my-app": {
  "forge": "github", "project_path": "octocat/my-app", "default_branch": "main",
  "owner": "engineering", "review": "factory", "enforces_mr_metadata": false,
  "actions": ["read", "review", "comment", "push_branch", "open_mr", "merge", "write_issue"]}}}'
t3 teatree config_setting set send_proxy_allowlist '["github:octocat/my-app"]'
kubectl rollout restart -n teatree deployment/admin deployment/worker
kubectl rollout status -n teatree deployment/admin --timeout=15m
kubectl rollout status -n teatree deployment/worker --timeout=15m
```

Put your own repository in place of `my-app` and `octocat/my-app`. `actions` is all teatree may do in that repository.
Leave out `merge` and you merge yourself. A repository that isn't listed can only be read. `send_proxy_allowlist` names
where teatree may write: without your repository in it there is no review note, and so no merge. A new shell on the server
needs the first two lines again before `kubectl` or `t3`.

## 6. Sign in

The dashboard is reachable from the server alone. Open a way to it there, and a tunnel from your own computer:

```bash
kubectl port-forward -n teatree service/admin 8000:8000 >/dev/null &     # on the server
ssh -L 8000:localhost:8000 <you>@<server>                                # on your computer
```

The first command ends with its shell or with the admin's pod: if the page stops answering, start it again.

Then link yourself to a sign-in and print a link. It works once, for two minutes:

```bash
t3 teatree operators invite octocat     # your GitHub login
t3 teatree operators sign-in-link
```

Open `http://localhost:8000` with the printed path behind it.

Two things to do once:

1. Open `/dash/me/secrets/` and add your GitHub token there too. teatree reads GitHub with the token of the instance and
   pushes branches with yours.
2. If you want to sign in with GitHub from now on, open `/dash/settings/github/` and press **Connect GitHub**.
   If the instance can't keep the app's secret, the page says why instead of showing the button.
   This was tested only against a stand-in for GitHub, never against GitHub itself. The one-use link always works.

## 7. What your tests need

Skip this if your project's tests need neither a database nor a browser. For a database, give every run pod a PostgreSQL
server of its own: add these lines to `~/teatree-instance/kustomization.yaml` and run the installer again.

```yaml
namespace: teatree
components:
  - ../teatree/deploy/kubernetes/components/run-database
```

If your suite reads its server from a variable whose name ends in `_URL`, name it in the repository's entry of step 5:
`"test_database_env": "DATABASE_URL"`. teatree's own tests use `FACTORY_TEST_DB_URL` that way.

Browser tests with Playwright run only for a suite you name in the setting `e2e_repos`
([an example](blueprint/configuration.md#101-configuration-store)); Chromium is in the image.

Name that suite if your project has pages. Before teatree opens a pull request that changes HTML, styles or templates, a
browser has to look at them, and the pods have no Docker to start your stack in. With a suite named, the pull request
opens, and its review and its merge wait for the suite's green run at that commit. Without one, teatree asks you on a
card each time whether the check may be skipped.

## 8. The first ticket

Start with something small that a test can prove.

1. Write an issue in your repository. Say what should be different and how one can tell.
2. In the dashboard's Inbox, under Messages, write to the coordinator: `start https://github.com/octocat/my-app/issues/1`.
3. Follow it on **Live** and **Board**: planning, coding, testing and review, each in a pod that ends with its step.
4. Answer the cards in the **Inbox**. teatree asks there when it needs a decision.
5. A merge waits for your yes, and no card asks for it. When the pull request is reviewed and its checks are green, write
   to the coordinator: `Merge https://github.com/octocat/my-app/pull/2`.

## When something is wrong

| What you see | Where to look |
|---|---|
| The installer stops | its last line names the reason; correct it and run the same command again |
| A pod doesn't become ready | `kubectl get pods -n teatree`, then `kubectl logs -n teatree <pod> --all-containers` |
| Nothing happens with a ticket | **Health** in the dashboard, and `t3 worker status` in the worker: `kubectl exec -n teatree deploy/worker -c worker -- t3 worker status` |
| A run can't install a package | the host is missing in `allowlist.txt`; add it and run the installer again |
| Anything else | `kubectl exec -n teatree deploy/worker -c worker -- t3 doctor check` |

## Change and remove

To change a value, edit `~/teatree-instance` and run the installer again. After a change to the code, build the image
again: its name follows the commit, so `newTag` changes too.

```bash
sudo ~/teatree/deploy/kubernetes/single-node/bootstrap.sh --uninstall --instance-dir ~/teatree-instance
```

shows what would be removed, and with `--yes` removes it: the instance **with its database**, k3s if this script installed
it, and the files it wrote.

## Other ways to sign in

Every page needs a signed-in person, and there are no passwords.

- **The link of step 6** always works. With several people, name the one it is for:
  `t3 teatree operators sign-in-link <login>`.
- **GitHub or GitLab**, once connected. GitHub takes the one press of step 6; GitLab needs an OAuth app in the setting
  `operator_oauth_apps`. Somebody who wasn't invited can't sign in.
- **From a checkout**, while working on teatree itself, `t3 admin` opens such a link ([contributing](contributing.md)).

Approving a merge request on GitLab in your name needs a consent of its own: `t3 login gitlab --approvals` gives it and
`t3 logout gitlab` takes it back. The details are in [operators](blueprint/operators.md).

## The first admin

`FACTORY_BOOTSTRAP_ADMIN` names the first admin once: the first start registers it, and a later start refuses once a
different admin exists. That admin holds the merge pool: the right to have a merge done. Every start gives it to the only
active admin when that admin doesn't hold it. How more people get in is described in
[operators](blueprint/operators.md#invitation-a-first-sign-in-never-grants-rights).

## Claude Code on your own computer

Optional, for people who also work in [Claude Code](https://code.claude.com): the plugin connects a session to the
instance. It needs the instance's MCP server reachable over HTTPS with a sign-in, which the steps above don't set up
([the MCP server over HTTP](deploy.md#the-mcp-server-over-http)). Then, in a session:

```text
/plugin marketplace add souliane/teatree
/plugin install t3@souliane
```

It asks for the address of that server. A computer needs nothing else: no clone, no Python and no `t3`.
[plugins.md](plugins.md) lists what it adds to a session.
