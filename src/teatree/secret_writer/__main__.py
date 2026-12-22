import argparse
import pwd
from collections.abc import Sequence
from pathlib import Path

from teatree.secret_writer.backends import Backend
from teatree.secret_writer.client import DEFAULT_SOCKET, SecretWriterClient
from teatree.secret_writer.server import SecretWriterServer


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m teatree.secret_writer")
    parser.add_argument("action", choices=("serve", "health"))
    parser.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    parser.add_argument("--caller-user", default="factory")
    parser.add_argument("--writer-user", default="factory", help="the account the writer serves as (health only)")
    parser.add_argument("--service-account", default="", help="the Google store's account (Google store only)")
    args = parser.parse_args(argv)
    if args.action == "health":
        try:
            writer_uid = pwd.getpwnam(args.writer_user).pw_uid
        except KeyError:
            parser.error("the secret writer's health requires the declared writer user")
        if not SecretWriterClient(args.socket, writer_uid=writer_uid).healthy():
            parser.exit(1, "the secret writer is not healthy\n")
        return
    try:
        caller_uid = pwd.getpwnam(args.caller_user).pw_uid
    except KeyError:
        parser.error("the secret writer requires the declared caller user")
    try:
        store = Backend.configured().store(google_account=args.service_account)
    except ValueError as refused:
        parser.error(str(refused))
    with SecretWriterServer(args.socket, store=store, caller_uid=caller_uid) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
