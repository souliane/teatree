"""Where the deploy kit's files live, in the source tree and in the image: the one home of every deploy path.

A leaf: it imports nothing from teatree, so any layer may read it without closing an import cycle.
"""

DEPLOY_DIR = "deploy"
IMAGE_DIR = f"{DEPLOY_DIR}/image"
KUBERNETES_DIR = f"{DEPLOY_DIR}/kubernetes"
#: The one image name the manifests use; an instance's kustomization replaces it with its own image and digest.
KUBERNETES_IMAGE = "teatree"
SINGLE_NODE_DIR = f"{KUBERNETES_DIR}/single-node"
SINGLE_NODE_BOOTSTRAP = f"{SINGLE_NODE_DIR}/bootstrap.sh"
#: Compose runs the admin on a laptop for development; it is never a way to deploy an instance.
LOCAL_DEVELOPMENT_COMPOSE = "dev/docker-compose.yml"

BASE_DOCKERFILE = f"{IMAGE_DIR}/Dockerfile.base"
RUNTIME_DOCKERFILE = f"{IMAGE_DIR}/Dockerfile"
IMAGE_DOCKERFILES = (RUNTIME_DOCKERFILE, BASE_DOCKERFILE)
ENTRYPOINT = f"{IMAGE_DIR}/entrypoint.sh"
#: Prints the base image's tag, a hash of every file its build reads, or its full reference under a registry prefix.
BASE_TAG_SCRIPT = f"{IMAGE_DIR}/base-tag.sh"

LAUNCHER_DIRECTORY = f"{IMAGE_DIR}/agent-bin"
#: The directory name the guarded git is found under; a PATH entry is the guard's by this name.
PRIV_BIN_NAME = "priv-bin"
PRIV_BIN = f"{IMAGE_DIR}/{PRIV_BIN_NAME}"
FORGE_ROUTES = f"{IMAGE_DIR}/forge-routes"
EGRESS_ALLOWLIST = f"{IMAGE_DIR}/egress/allowlist.txt"

HEADLESS_SETTINGS_TEMPLATE = f"{DEPLOY_DIR}/claude-settings.template.json"

#: Where the image holds the source tree.
IMAGE_SRC_DIR = "/src"
IMAGE_HOME = "/home/factory"
#: The home volume's folder the runs write their checkouts in.
WORKSPACE_MOUNT = f"{IMAGE_HOME}/workspace"
#: The image's account by number, so a pod can require a non-root user; Dockerfile.base and the manifests copy them.
IMAGE_UID = 1001
IMAGE_GID = 1001
#: The control database's server in the kit: the official image's Debian variant, which creates its postgres account
#: as uid and gid 999 (the Alpine variant uses 70), so the pod can require it by number.
DATABASE_MAJOR = 17
DATABASE_IMAGE = f"postgres:{DATABASE_MAJOR}-trixie"
DATABASE_UID = 999
DATABASE_GID = 999
POSTGRES_COMPONENT_DIR = f"{KUBERNETES_DIR}/components/postgres"
#: The optional component that gives each run pod a PostgreSQL server of its own (the same image), as a sidecar.
RUN_DATABASE_COMPONENT_DIR = f"{KUBERNETES_DIR}/components/run-database"
RUN_DATABASE_CONTAINER = "run-database"
#: The claim init, the roles and the receiver mount at the control state directory (spool, watermark, the old file).
CONTROL_STATE_CLAIM = "control-db"
#: Each policy that reaches the API server carries this label; its first egress rule's one peer is the server's address.
API_SERVER_LABEL = "factory-egress"
API_SERVER_LABEL_VALUE = "api-server"
#: Where one instance patch over the labelled policies writes the address.
API_SERVER_ADDRESS_PATH = "/spec/egress/0/to/0/ipBlock/cidr"
#: The kit's address, from a documentation range: it reaches nothing until the instance names its API server's.
API_SERVER_PLACEHOLDER = "192.0.2.1/32"
#: The port the API server listens on behind its Service (k3s, kubeadm); the policies open it to that address only.
API_SERVER_PORT = 6443
#: The folder of each gunicorn's control socket: in the image, so in each container's own filesystem, never a volume.
GUNICORN_CONTROL_DIR = "/run/factory-gunicorn"
_IMAGE_PATH = (
    "/opt/factory/venv/bin",
    "/opt/factory/clis/bin",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
    f"{IMAGE_HOME}/.local/bin",
)
#: The PATH the manifests give init and admin: the guarded git first, the image's own tools, the home bin last.
GUARDED_PATH = ":".join((f"{IMAGE_SRC_DIR}/{PRIV_BIN}", *_IMAGE_PATH))
#: A run pod's PATH: its launchers first, so its t3, uv, ruff, ty, gh and glab are the ones that serve a run.
RUN_PATH = ":".join((f"{IMAGE_SRC_DIR}/{LAUNCHER_DIRECTORY}", *_IMAGE_PATH))
