# The one teatree runtime image: every role (FACTORY_ROLE) runs from it, so an instance deploys a single digest.
#
#   docker build -f deploy/image/Dockerfile \
#       --build-arg BASE_IMAGE=<registry>/teatree-base@sha256:<digest> \
#       --build-arg FACTORY_REVISION="$(git rev-parse HEAD)" \
#       --build-arg FACTORY_IMAGE_REF=<registry>/teatree:<tag> -t <registry>/teatree:<tag> .

ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS runtime

COPY --chmod=0755 deploy/image/entrypoint.sh /usr/local/bin/entrypoint.sh

USER factory
WORKDIR /home/factory

RUN --mount=type=bind,source=scripts/hooks/gitleaks.py,target=/tmp/gitleaks.py \
    XDG_CACHE_HOME=/opt/factory python /tmp/gitleaks.py version

# The tree is copied piece by piece: what changes least comes first, so its layers survive an edit of the code.
COPY --chown=factory:factory .apm/ /src/.apm/
COPY --chown=factory:factory .ast-grep/ /src/.ast-grep/
COPY --chown=factory:factory .claude/ /src/.claude/
COPY --chown=factory:factory .claude-plugin/ /src/.claude-plugin/
COPY --chown=factory:factory agents/ /src/agents/
COPY --chown=factory:factory e2e/ /src/e2e/
COPY --chown=factory:factory evals/ /src/evals/
COPY --chown=factory:factory hooks/ /src/hooks/
COPY --chown=factory:factory output-styles/ /src/output-styles/
COPY --chown=factory:factory skills/ /src/skills/
COPY --chown=factory:factory deploy/ /src/deploy/
COPY --chown=factory:factory docs/ /src/docs/
COPY --chown=factory:factory scripts/ /src/scripts/
COPY --chown=factory:factory \
    .gitignore .gitleaks.toml .gitleaksignore .mcp.json .pre-commit-config.yaml .python-version \
    AGENTS.md CLAUDE.md LICENSE README.md apm.yml manage.py settings.json \
    pyproject.toml uv-overrides.txt uv.lock /src/
COPY --chown=factory:factory src/ /src/src/

# The agent-home stage resolves the tree as a main clone (FACTORY_SRC_DIR=/src), which needs a repository, not a commit.
RUN UV_PROJECT_ENVIRONMENT=/opt/factory/venv \
        uv sync --frozen --offline --no-dev --extra google --extra slack --inexact --directory /src && \
    git init -q -b main /src

# The commit the image was built from: the generation the baked tree and every boot marker are stamped with, without
# which the control-database guard resolves no database, so it is stamped before t3 first runs.
ARG FACTORY_REVISION=
ENV FACTORY_GENERATION=${FACTORY_REVISION}
RUN printf '%s' "$FACTORY_REVISION" | grep -Eqx '[0-9a-f]{40}' || \
        { printf 'FACTORY_REVISION must name the full commit the image is built from\n' >&2; exit 1; } && \
    printf '%s\n' "$FACTORY_REVISION" >/src/.teatree-generation && \
    printf '.teatree-generation\n' >>/src/.git/info/exclude && \
    t3 --help >/dev/null

# The marketplace's t3 source: the agent-home stage links the plugin from here.
RUN mkdir -p /src/plugins && ln -sfn .. /src/plugins/t3

ARG FACTORY_IMAGE_REF=teatree:local
ENV FACTORY_IMAGE_REF=${FACTORY_IMAGE_REF}
ARG FACTORY_CREATED=unknown
LABEL org.opencontainers.image.revision="${FACTORY_REVISION}" \
      org.opencontainers.image.created="${FACTORY_CREATED}"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
