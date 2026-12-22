import sys
from typing import Annotated

import httpx
import typer
from django_typer.management import TyperCommand

from teatree.forge_client.forge_read import RAW_READS, read_json, read_raw
from teatree.forge_identity.types import RefusalError


class Command(TyperCommand):
    help = (
        "Read a project's forge API through the worker and record why. GET only; JSON up to 1 MiB, "
        f"or with --raw {RAW_READS} as bytes up to 256 MiB."
    )

    def handle(
        self,
        api_path: Annotated[str, typer.Argument(help="Relative projects/<encoded path or known id>/... API path.")],
        *,
        why: Annotated[str, typer.Option(help="Why this run needs the read.")],
        raw: Annotated[bool, typer.Option(help=f"Write the answer as bytes: {RAW_READS}.")] = False,
    ) -> None:
        try:
            body = read_raw(api_path, why=why) if raw else read_json(api_path, why=why)
        except (RefusalError, ValueError) as exc:
            self.stderr.write(str(exc))
            raise SystemExit(1) from exc
        except httpx.HTTPError as exc:
            status = (
                f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            )
            self.stderr.write(f"forge read failed: {status}")
            raise SystemExit(1) from exc
        except Exception as exc:
            # The read holds the worker credential: whatever fails, only the type name leaves, never a traceback.
            self.stderr.write(f"forge read failed: {type(exc).__name__}")
            raise SystemExit(1) from exc
        if isinstance(body, str):
            self.stdout.write(body)
            return
        sys.stdout.buffer.write(body)
        sys.stdout.buffer.flush()
