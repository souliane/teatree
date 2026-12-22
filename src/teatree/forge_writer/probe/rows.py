"""The probe rows that ask a question and change nothing: the writer, the metadata server and the bot."""

import httpx

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_identity.expected_levels import expected_bot_levels
from teatree.forge_identity.introspect import UNREADABLE_ERRORS, access_level, signed_in_user
from teatree.forge_writer.relay import ForgeWriterRelay, ForgeWriterUnavailableError, WriterHealth
from teatree.forge_writer.venue import metadata_address, metadata_guard_opted_out
from teatree.utils.tcp_probe import probe_tcp_endpoint

WRITER_CHECK = "forge-writer"
METADATA_CHECK = "forge-writer:metadata"
BOT_CHECK = "forge-writer:bot"
OWNER_POOL_CHECK = "forge-writer:owner-pool"


def health_row(relay: ForgeWriterRelay | None) -> tuple[Row, WriterHealth | None]:
    if relay is None:
        return Row(WRITER_CHECK, State.OK, "no forge writer on this venue: its one store holds every token"), None
    try:
        health = relay.health()
    except (ForgeWriterUnavailableError, httpx.HTTPError) as exc:
        return Row(WRITER_CHECK, State.RED, f"the forge writer does not answer ({exc})"), None
    if health.get("guard"):
        return Row(WRITER_CHECK, State.RED, f"its guard cannot run ({health['guard']}): it refuses every write"), health
    if health.get("readable"):
        return _with_caps(_readable_row(health), health.get("limits")), health
    detail = (
        f"answers on its socket but the bot's token is not readable ({health.get('problem')}): it refuses every write"
    )
    return _with_caps(Row(WRITER_CHECK, State.WARN, detail), health.get("limits")), health


def _with_caps(row: Row, reported: object) -> Row:
    if not isinstance(reported, dict) or not {"per_item_per_hour", "per_day"} <= reported.keys():
        return Row(row.check, _at_least_warn(row.state), f"{row.detail}; it does not report its write caps")
    caps = f"caps {int(reported['per_item_per_hour'])} per item per hour and {int(reported['per_day'])} per day"
    return Row(row.check, row.state, f"{row.detail}; {caps}")


def _at_least_warn(state: State) -> State:
    return State.WARN if state is State.OK else state


def _readable_row(health: WriterHealth) -> Row:
    held = f"it holds the bot's token ({health.get('account') or 'account not reported'})"
    if health.get("log"):
        return Row(
            WRITER_CHECK,
            State.WARN,
            f"answers on its socket and {held}, but its Slack line is not posting ({health['log']})",
        )
    return Row(WRITER_CHECK, State.OK, f"answers on its socket; {held}")


def metadata_row() -> Row:
    probe = probe_tcp_endpoint(metadata_address())
    if probe.reachable is None:
        return Row(METADATA_CHECK, State.RED, f"metadata reachability is unknown ({probe.detail})")
    if not probe.reachable:
        return Row(METADATA_CHECK, State.OK, f"{probe.detail} from this container")
    detail = f"{probe.detail} from here, so a shell here can obtain the VM service account's token"
    if metadata_guard_opted_out():
        return Row(METADATA_CHECK, State.WARN, f"{detail} (FACTORY_METADATA_GUARD=off)")
    return Row(METADATA_CHECK, State.RED, detail)


def _bot_level(path: str, bot_token: str, user_id: int) -> int | None:
    try:
        return access_level(path, bot_token, user_id)
    except UNREADABLE_ERRORS:
        return None


def _writer_account_row(health: WriterHealth | None, bot_account: str) -> Row | None:
    writer_account = (health or {}).get("account")
    if health is not None and not writer_account:
        return Row(BOT_CHECK, State.WARN, "the writer does not report the account its token signs in as")
    if writer_account and writer_account.casefold() != bot_account.casefold():
        return Row(
            BOT_CHECK, State.WARN, f"the writer signs in as {writer_account}, not as the factory bot {bot_account}"
        )
    return None


def bot_membership_row(health: WriterHealth | None, *, bot_token: str) -> Row:
    try:
        user_id, bot_account = signed_in_user(bot_token)
    except UNREADABLE_ERRORS as exc:
        return Row(BOT_CHECK, State.WARN, f"the factory bot's own token could not be read ({type(exc).__name__})")
    expected = expected_bot_levels()
    levels = {path: _bot_level(path, bot_token, user_id) for path in sorted(expected)}
    differing = [
        f"{path} (measured {level}, expected {expected[path]})"
        for path, level in levels.items()
        if level is not None and level != expected[path]
    ]
    unread = [path for path, level in levels.items() if level is None]
    if differing:
        return Row(BOT_CHECK, State.RED, f"the bot's level differs: {', '.join(differing)}")
    if account_row := _writer_account_row(health, bot_account):
        return account_row
    if unread:
        return Row(BOT_CHECK, State.WARN, f"the bot's level on {', '.join(unread)} could not be read")
    if not levels:
        return Row(BOT_CHECK, State.WARN, "no repository declared: the instance's repos setting names none")
    return Row(BOT_CHECK, State.OK, f"the factory bot holds the expected level on {len(levels)} declared project(s)")


def owner_pool_row(health: WriterHealth | None) -> Row:
    """Whether the writer holds an owner pool it can approve with: its handle and until, never its token."""
    pool = (health or {}).get("owner_pool")
    if not isinstance(pool, dict):
        return Row(OWNER_POOL_CHECK, State.WARN, "the writer does not report its owner pool")
    handle, until, problem = (str(pool.get(key) or "") for key in ("handle", "until", "problem"))
    if handle and not problem:
        return Row(OWNER_POOL_CHECK, State.OK, f"the owner pool holds {handle} until {until}")
    if not handle and not pool.get("error_class"):
        return Row(OWNER_POOL_CHECK, State.WARN, f"the owner pool is not read yet: {problem or 'no answer'}")
    return Row(OWNER_POOL_CHECK, State.RED, f"no owner approval can be sent: {problem or 'the owner pool is unusable'}")
