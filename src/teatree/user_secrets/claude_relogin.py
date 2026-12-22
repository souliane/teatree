"""A person's refused Claude login signed in again over the messenger, through the Claude command's own sign-in.

The command prints a sign-in link and waits for the code the sign-in page shows. The link reaches the person on a card,
and the code they send back on that card goes to the same command, once and before the sign-in closes. The new login
replaces the refused one and is asked for its usage, which says whether it serves again.
"""

import datetime as dt
import fcntl
import os
import pty
import re
import select
import signal
import struct
import termios
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.db.models import QuerySet
from django.tasks import task
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from teatree.core.admission.dispatch_mask import job_outstanding
from teatree.core.asking.ladder import ask
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.owner_dm.card_send import tell_after_commit
from teatree.credential_health import SourceHealth
from teatree.ops.models import UserSecret
from teatree.scan_signal import ScanSignal
from teatree.task_queues import CHEAP_TASK_QUEUE
from teatree.types import AdminCardKind
from teatree.user_secrets.token_check import check
from teatree.utils.run import Popen, spawn_session_leader

CARD_PREFIX = f"{AdminCardKind.CREDENTIALS.value}claude-login:"
SIGN_IN_COMMAND = ("claude", "setup-token")
#: The pasted-code sign-in holds its state in the command that printed the link, so it lives only this long.
EXCHANGE = dt.timedelta(minutes=10)
_PRINT_SECONDS = 60.0
_POLL_SECONDS = 2.0
#: Both end in whitespace, so a read that stops inside one is not taken for the whole.
_LINK = re.compile(r"https://(?:claude\.ai|claude\.com)/\S*oauth/authorize\?\S+(?=\s)")
_LOGIN = re.compile(r"sk-ant-oat\d+-[\w-]+(?=\s)")
_TERMINAL_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_TASK_PATH = f"{__name__}.renew_claude_login"


@dataclass
class _SignInCommand:
    process: Popen[str]
    terminal: int
    shown: str = ""

    def wait_for(self, pattern: re.Pattern[str], *, seconds: float) -> re.Match[str] | None:
        deadline = time.monotonic() + seconds
        while not (found := pattern.search(self.shown)) and (left := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select([self.terminal], [], [], min(left, 1.0))
            if not ready:
                if self.process.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(self.terminal, 4096)
            except OSError:
                break
            if not chunk:
                break
            self.shown += _TERMINAL_CODES.sub("", chunk.decode(errors="replace"))
        return found

    @sensitive_variables("code")
    def type_in(self, code: str) -> None:
        os.write(self.terminal, f"{code}\r".encode())


@contextmanager
def _sign_in_command(argv: tuple[str, ...]) -> Iterator[_SignInCommand]:
    # The command draws a terminal page: a terminal this wide keeps the long sign-in link on one line.
    terminal, command_end = pty.openpty()
    fcntl.ioctl(command_end, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 2000, 0, 0))
    process = spawn_session_leader(argv, stdio=(command_end, command_end, command_end))
    os.close(command_end)
    try:
        yield _SignInCommand(process, terminal)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        os.close(terminal)


def _cards_of(login: UserSecret) -> QuerySet[DeferredQuestion]:
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{CARD_PREFIX}{login.pk}:{login.fingerprint}:")


def _may_ask(login: UserSecret, now: dt.datetime) -> bool:
    """One sign-in at a time, and a second card for the same login only after its person answered the first."""
    if job_outstanding(_TASK_PATH, login.pk, running_since=now - EXCHANGE - dt.timedelta(seconds=_PRINT_SECONDS)):
        return False
    return not _cards_of(login).filter(answered_at__isnull=True).exists()


def logins_to_renew(now: dt.datetime) -> list[UserSecret]:
    refused = AnthropicTokenUsage.objects.filter(status_5h=SourceHealth.INVALID.value).values("pass_path")
    logins = UserSecret.objects.filter(kind="claude", state=UserSecret.State.ACTIVE, container_id__in=refused)
    return [login for login in logins.select_related("operator") if _may_ask(login, now)]


def _ask(login: UserSecret, link: str) -> DeferredQuestion:
    question = f"What code did the Claude sign-in page show you for your login {login.label}?"
    card = QuestionCard(
        decision=AdminDecision.CREDENTIALS,
        checked=(f"Anthropic refused your Claude login {login.label}, so no run can use it.",),
        blocker="Only you can sign in to your Claude account.",
        why="Your runs on this login wait until you sign in again.",
        links=(("Claude sign-in page", link),),
        about=CardSubject.factory(f"Your Claude login {login.label}"),
        if_unanswered="The sign-in closes after ten minutes and the login stays out of use.",
    )
    marker = f"{CARD_PREFIX}{login.pk}:{login.fingerprint}:{_cards_of(login).count() + 1}"
    return ask(question, card=card, marker=marker).row


def _code_sent_back(row: DeferredQuestion, state: str, *, until: dt.datetime, pause: Callable[[float], object]) -> str:
    """The code its person sent on *row* for this sign-in, taken once and blanked; empty when none may be used."""
    while row.is_pending and timezone.now() < until:
        pause(_POLL_SECONDS)
        row.refresh_from_db()
    if row.is_pending:
        row.mark_stale("the sign-in closed before a code came back")
        return ""
    with transaction.atomic():
        taken = DeferredQuestion.objects.filter(pk=row.pk, applied_at__isnull=True).update(
            applied_at=timezone.now(), answer_text=""
        )
        DeferredQuestionAudit.objects.filter(question_id=row.pk).update(answer_text="")
    code = row.answer_text.strip().strip("`").strip()
    from_its_person = row.resolved_via in DeferredQuestion.ADMIN_ANSWER_CHANNELS
    of_this_sign_in = "#" not in code or code.rpartition("#")[2] == state
    return code if taken and from_its_person and of_this_sign_in and code else ""


@sensitive_variables("code", "renewed")
def renew(login: UserSecret, *, pause: Callable[[float], object] = time.sleep) -> str:
    """Sign *login* in again with its person; what they are told, which never carries the code or the login."""
    with _sign_in_command(SIGN_IN_COMMAND) as command:
        if (link := command.wait_for(_LINK, seconds=_PRINT_SECONDS)) is None:
            return "the sign-in command printed no sign-in link"
        state = parse_qs(urlsplit(link.group(0)).query).get("state", [""])[0]
        row = _ask(login, link.group(0))
        if not (code := _code_sent_back(row, state, until=timezone.now() + EXCHANGE, pause=pause)):
            return _tell(row, f"No code from this sign-in came back, so your Claude login {login.label} stays out.")
        command.type_in(code)
        renewed = command.wait_for(_LOGIN, seconds=_PRINT_SECONDS)
    if renewed is None:
        return _tell(row, f"Claude did not take that code, so your Claude login {login.label} stays out.")
    if UserSecret.objects.rotate(login.operator, "claude", renewed.group(0), label=login.label) is None:
        return _tell(row, f"Your Claude login {login.label} was removed meanwhile, so nothing was stored.")
    probe = check("claude", renewed.group(0), handle=login.operator.gitlab_handle)
    if probe.ok:
        return _tell(row, f"Your Claude login {login.label} works again.")
    return _tell(row, f"Your Claude login {login.label} is stored again, but {probe.detail}.")


def _tell(row: DeferredQuestion, said: str) -> str:
    tell_after_commit(row, said, key=f"claude-login-renewed:{row.pk}")
    return said


@task(queue_name=CHEAP_TASK_QUEUE)
def renew_claude_login(login_pk: int) -> str:
    login = UserSecret.objects.select_related("operator").filter(pk=login_pk, state=UserSecret.State.ACTIVE).first()
    return "the login was removed" if login is None else renew(login)


@dataclass
class ClaudeLoginRenewalScanner:
    name: str = field(default="claude_login_renewal", init=False)

    @staticmethod
    def scan() -> list[ScanSignal]:
        for login in logins_to_renew(timezone.now()):
            renew_claude_login.enqueue(login.pk)
        return []
