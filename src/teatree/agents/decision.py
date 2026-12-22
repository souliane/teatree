"""The decision model beside the language model: which kinds it sees or decides, its client and its record.

:func:`teatree.agents.judge.judge` is the one caller in production. The model answers one closed question about a
state with a probability per answer and a confidence; a failure to answer is recorded with its cause and the language
model decides, so an unreachable model never reads as an unclear answer.
"""

import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from dataclasses import replace as dataclasses_replace
from enum import StrEnum
from types import MappingProxyType
from typing import TypedDict
from urllib.parse import urlsplit

from asgiref.sync import async_to_sync

from teatree.agents.comparison_queue import ComparisonQueue
from teatree.config import get_effective_settings
from teatree.config.agent_enums import DecisionModelMode
from teatree.config.settings_agent import DECISION_MODEL_ACCOUNT_ENTRY, DECISION_MODEL_KEY_ENTRY
from teatree.core.telemetry.decision_record import Comparison, DecisionLedger, ModelError, Source
from teatree.utils.command_redaction import scrub, shows_credential
from teatree.utils.secrets import SecretStoreError, read_pass

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
UNCLEAR = "unclear"
MAX_INPUT_TOKENS = 65_536
_QUESTION = "decision"
# Fenced JSON, the densest text measured on the backend, ran at 2.54 UTF-8 bytes a token; counting bytes keeps accented
# text inside the window too, and a request fills at most nine tenths of it, for text denser than any measured.
_BYTES_PER_TOKEN = 2.5
_SENT_TOKENS = MAX_INPUT_TOKENS * 9 // 10
_UNCLEAR_MEANING = "None of the other answers plainly fits."
_SETTING_KEYS = frozenset({"decision_model", "decision_model_url", "decision_model_name"})


class _ChoiceQuestion(TypedDict):
    type: str
    instructions: str
    criteria: dict[str, str]


class _Request(TypedDict):
    model: str
    state: str
    questions: dict[str, _ChoiceQuestion]


class _StatusError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class Kind(StrEnum):
    OPTION = "option"
    SETTLES = "settles"
    INTENT = "intent"
    TICKET_WANTED = "ticket_wanted"
    E2E_NEED = "e2e_need"
    SECOND_OPINION = "second_opinion"
    WORK_DISPOSITION = "work_disposition"
    STANDING_RULE = "standing_rule"
    EVENT_INTENT = "event_intent"
    MERGE_ORDER = "merge_order"
    TICKET_KIND = "ticket_kind"
    FAILURE_FAMILY = "failure_family"
    ON_BEHALF_ORDER = "on_behalf_order"
    COMMENT_EVIDENCE_CLAIM = "comment_evidence_claim"
    COMMENT_CHATTER = "comment_chatter"
    COMMENT_GENERAL_INLINE = "comment_general_inline"
    COMMENT_BLOCKER_DEFERRED = "comment_blocker_deferred"
    COMMENT_MACHINERY = "comment_machinery"
    COMPLETION_CLAIM = "completion_claim"
    ACCEPTANCE_CRITERION = "acceptance_criterion"
    TASK_GOAL = "task_goal"
    OWNER_WORDS = "owner_words"
    FINDING_RATIONALE = "finding_rationale"
    BACKLOG_TRIAGE = "backlog_triage"
    TICKET_START = "ticket_start"
    REPEAT_WORK_DELIVERED = "repeat_work_delivered"
    EVAL_CRITERION = "eval_criterion"
    CRITIC_ITEM = "critic_item"
    CARD_PRECEDENT = "card_precedent"
    EXECUTION_TIER = "execution_tier"
    SHELL_PERMISSION = "shell_permission"


@dataclass(frozen=True, slots=True)
class KindPolicy:
    """A kind decides only once the replay has shown the confidence from which its answers can be trusted."""

    asked: bool
    threshold: float | None = None

    @property
    def decides(self) -> bool:
        return self.threshold is not None


KINDS: Mapping[Kind, KindPolicy] = MappingProxyType(
    {
        # The full benchmark found it wrong at 0.99, so no threshold is safe yet.
        Kind.OPTION: KindPolicy(asked=True),
        Kind.SETTLES: KindPolicy(asked=True, threshold=0.80),
        Kind.INTENT: KindPolicy(asked=True, threshold=0.96),
        Kind.TICKET_WANTED: KindPolicy(asked=True, threshold=0.80),
        Kind.E2E_NEED: KindPolicy(asked=True, threshold=0.98),
        Kind.WORK_DISPOSITION: KindPolicy(asked=True, threshold=0.91),
        Kind.STANDING_RULE: KindPolicy(asked=True, threshold=0.80),
        Kind.EVENT_INTENT: KindPolicy(asked=True, threshold=0.80),
        Kind.MERGE_ORDER: KindPolicy(asked=True, threshold=0.80),
        Kind.TICKET_KIND: KindPolicy(asked=True, threshold=0.80),
        Kind.FAILURE_FAMILY: KindPolicy(asked=True, threshold=0.80),
        # The benchmark did not measure it.
        Kind.ON_BEHALF_ORDER: KindPolicy(asked=True),
        Kind.COMMENT_EVIDENCE_CLAIM: KindPolicy(asked=True, threshold=0.91),
        Kind.COMMENT_CHATTER: KindPolicy(asked=True, threshold=0.91),
        Kind.COMMENT_GENERAL_INLINE: KindPolicy(asked=True, threshold=0.91),
        Kind.COMMENT_BLOCKER_DEFERRED: KindPolicy(asked=True, threshold=0.86),
        Kind.COMMENT_MACHINERY: KindPolicy(asked=True, threshold=0.80),
        Kind.COMPLETION_CLAIM: KindPolicy(asked=True, threshold=0.80),
        Kind.ACCEPTANCE_CRITERION: KindPolicy(asked=True, threshold=0.80),
        Kind.TASK_GOAL: KindPolicy(asked=True, threshold=0.80),
        Kind.OWNER_WORDS: KindPolicy(asked=True, threshold=0.83),
        Kind.FINDING_RATIONALE: KindPolicy(asked=True, threshold=0.80),
        Kind.BACKLOG_TRIAGE: KindPolicy(asked=True, threshold=0.80),
        Kind.TICKET_START: KindPolicy(asked=True, threshold=0.87),
        Kind.REPEAT_WORK_DELIVERED: KindPolicy(asked=True, threshold=0.80),
        Kind.EVAL_CRITERION: KindPolicy(asked=True, threshold=0.80),
        Kind.CRITIC_ITEM: KindPolicy(asked=True, threshold=0.80),
        Kind.CARD_PRECEDENT: KindPolicy(asked=True, threshold=0.95),
        Kind.EXECUTION_TIER: KindPolicy(asked=True, threshold=0.80),
        Kind.SHELL_PERMISSION: KindPolicy(asked=True, threshold=0.80),
        # Its input is other people's text and its answer lets an action through.
        Kind.SECOND_OPINION: KindPolicy(asked=False),
    }
)


def policy(kind: Kind) -> KindPolicy:
    return KINDS[kind]


class Writer(StrEnum):
    """Who wrote the words a view carries: text colleagues or third parties wrote never leaves for the model."""

    OWNER = "owner"
    OWN_REPOSITORY = "own_repository"
    TEATREE = "teatree"
    OTHERS = "others"


@dataclass(frozen=True, slots=True)
class ModelView[T]:
    """The closed question the decision model can answer, and how its answers map to the caller's own."""

    state: str
    instructions: str
    criteria: Mapping[str, str]
    decided: Callable[[str], T | None]
    label: Callable[[T], str | None]
    writer: Writer = Writer.OTHERS
    cut: bool = False

    @property
    def leaves(self) -> bool:
        return self.writer is not Writer.OTHERS

    @property
    def shows_credential(self) -> bool:
        texts = (self.state, self.instructions, *self.criteria, *self.criteria.values())
        return any(shows_credential(text) for text in texts)


@dataclass(frozen=True, slots=True)
class ModelAnswer:
    choice: str = ""
    probabilities: Mapping[str, float] = field(default_factory=dict)
    confidence: float | None = None
    error: str = ""
    milliseconds: int = 0
    input_tokens: int | None = None
    cut: bool = False

    def sure_choice(self, kind: Kind) -> str:
        """The choice the model may decide with: not unclear, its probability at the kind's threshold, else empty."""
        threshold = KINDS[kind].threshold
        sure = (
            threshold is not None and self.choice != UNCLEAR and self.probabilities.get(self.choice, 0.0) >= threshold
        )
        return self.choice if sure and self.choice else ""


@dataclass(frozen=True, slots=True)
class Backend:
    url: str
    model: str
    key_entry: str = DECISION_MODEL_KEY_ENTRY

    def address(self) -> str | ModelError:
        """``{model}`` in the URL becomes the model asked and ``{account}`` the account stored beside the key."""
        url = self.url.replace("{model}", self.model)
        if "{account}" in url:
            account = _key(DECISION_MODEL_ACCOUNT_ENTRY)
            if isinstance(account, ModelError):
                return account
            if not account.isalnum():
                return ModelError.KEY_UNREADABLE
            url = url.replace("{account}", account)
        return url if _carries_the_key(url) else ModelError.REFUSED_URL


@dataclass(frozen=True, slots=True)
class Endpoint:
    mode: DecisionModelMode
    backend: Backend


def endpoint() -> Endpoint | None:
    """Where the decision model listens, or ``None`` when the language model decides alone."""
    settings = get_effective_settings(only_keys=_SETTING_KEYS)
    backend = configured_backend()
    if settings.decision_model == DecisionModelMode.NO or not (backend.url and backend.model):
        return None
    return Endpoint(DecisionModelMode(settings.decision_model), backend)


def configured_backend() -> Backend:
    """The configured decision model whatever the mode, for comparing it offline; an empty URL when none is set."""
    settings = get_effective_settings(only_keys=_SETTING_KEYS)
    return Backend(settings.decision_model_url.strip().rstrip("/"), settings.decision_model_name.strip())


def ask_model[T](view: ModelView[T], backend: Backend) -> ModelAnswer:
    """One request, never retried and never redirected; every failure is an answer carrying its cause."""
    if not view.leaves or view.shows_credential:
        return ModelAnswer(error=ModelError.WITHHELD)
    started = time.monotonic()
    try:
        answer = _answer(view, backend)
    except Exception:
        logger.exception("the decision model call failed in a way no cause names")
        answer = ModelAnswer(error=ModelError.FAILED)
    return dataclasses_replace(answer, milliseconds=milliseconds_since(started))


def _answer[T](view: ModelView[T], backend: Backend) -> ModelAnswer:
    import httpx2

    criteria = _criteria(view.criteria)
    body, cut = _request(view, criteria, backend.model)
    url = backend.address()
    if isinstance(url, ModelError):
        return ModelAnswer(error=url, cut=cut)
    key = _key(backend.key_entry)
    if isinstance(key, ModelError):
        return ModelAnswer(error=key, cut=cut)
    try:
        payload = _post(url, key, body)
    except _StatusError as status:
        error = ModelError.http(status.status)
    except httpx2.TimeoutException:
        error = ModelError.TIMEOUT
    except (httpx2.InvalidURL, UnicodeError):
        error = ModelError.REFUSED_URL
    except httpx2.HTTPError:
        error = ModelError.UNREACHABLE
    except (ValueError, RecursionError):
        error = ModelError.UNREADABLE
    else:
        return _read(payload, criteria, cut=cut)
    return ModelAnswer(error=error, cut=cut)


def _criteria(given: Mapping[str, str]) -> dict[str, str]:
    criteria = {_text(scrub(label)): _text(scrub(meaning)) for label, meaning in given.items() if label != UNCLEAR}
    return {**criteria, UNCLEAR: _UNCLEAR_MEANING}


class StateWindow:
    """The room a state has in the model's input window, in UTF-8 bytes."""

    @staticmethod
    def size(text: str) -> int:
        return len(_text(text).encode())

    @classmethod
    def room(cls, instructions: str, criteria: Mapping[str, str]) -> int:
        return cls.beside(
            _ChoiceQuestion(type="choice", instructions=_text(instructions), criteria=_criteria(criteria))
        )

    @classmethod
    def beside(cls, question: _ChoiceQuestion) -> int:
        return max(int(_SENT_TOKENS * _BYTES_PER_TOKEN) - cls.size(json.dumps(question, ensure_ascii=False)), 0)


def _request[T](view: ModelView[T], criteria: dict[str, str], model: str) -> tuple[_Request, bool]:
    question = _ChoiceQuestion(type="choice", instructions=_text(scrub(view.instructions)), criteria=criteria)
    room = StateWindow.beside(question)
    state = _text(scrub(view.state)).encode()
    cut = view.cut or len(state) > room
    if len(state) > room:
        logger.warning("a decision model state of %s bytes is cut to %s", len(state), room)
    shown = state[:room].decode(errors="ignore")
    return _Request(model=model, state=shown, questions={_QUESTION: question}), cut


def _key(entry: str) -> str | ModelError:
    try:
        key = read_pass(entry)
    except SecretStoreError:
        return ModelError.KEY_UNREADABLE
    if not key:
        return ModelError.NO_KEY
    return key if key.isascii() and key.isprintable() else ModelError.KEY_UNREADABLE


def _carries_the_key(url: str) -> bool:
    try:
        parts = urlsplit(url)
        usable_port = parts.port != 0
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname) and usable_port and "@" not in parts.netloc


def _text(text: str) -> str:
    # Replace lone surrogates before the request is encoded as UTF-8.
    return text.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="replace")


@async_to_sync
async def _post(url: str, key: str, body: _Request) -> object:
    import httpx2

    async with httpx2.AsyncClient(trust_env=False, timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        response = await client.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    if response.status_code != httpx2.codes.OK:
        raise _StatusError(response.status_code)
    return response.json()


def _read(payload: object, criteria: Collection[str], *, cut: bool) -> ModelAnswer:
    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    match payload:
        case {"answers": dict() as answers, "usage": {"input_tokens": int() as input_tokens}}:
            answer = answers.get(_QUESTION)
        case _:
            return ModelAnswer(error=ModelError.UNREADABLE, cut=cut)
    match answer:
        case {"choice": str() as choice, "confidence": confidence, "probabilities": dict() as given} if _is_probability(
            confidence
        ) and all(_is_probability(value) for value in given.values()):
            pass
        case _:
            return ModelAnswer(error=ModelError.UNREADABLE, cut=cut)
    if choice not in given:
        return ModelAnswer(error=ModelError.UNREADABLE, cut=cut)
    if choice not in criteria:
        return ModelAnswer(error=ModelError.OUTSIDE_OPTIONS, cut=cut)
    probabilities = {label: float(given.get(label, 0.0)) for label in criteria}
    return ModelAnswer(choice, probabilities, float(confidence), input_tokens=input_tokens, cut=cut)


def _is_probability(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 1


@dataclass(frozen=True, slots=True)
class Pairing[T]:
    """One question both backends were or could be asked, for the record."""

    kind: Kind
    view: ModelView[T]
    mode: DecisionModelMode

    def record(
        self,
        answer: ModelAnswer | None,
        *,
        used: Source,
        llm_label: str | None = None,
        llm_milliseconds: int | None = None,
        skipped: bool = False,
    ) -> None:
        if answer is not None and answer.error:
            logger.warning("the decision model failed on a %s question: %s", self.kind, answer.error)
        _LEDGER.append(
            Comparison(
                kind=self.kind,
                fingerprint=fingerprint(self.view),
                mode=self.mode,
                used=used,
                llm_choice=self.position(llm_label),
                model_choice=self.position(answer.choice) if answer is not None and answer.choice else None,
                model_probability=answer.probabilities.get(answer.choice) if answer is not None else None,
                model_confidence=answer.confidence if answer is not None else None,
                input_tokens=answer.input_tokens if answer is not None else None,
                llm_ms=llm_milliseconds,
                model_ms=answer.milliseconds if answer is not None and not skipped else None,
                error=answer.error if answer is not None else "",
                skipped=skipped,
                cut=answer.cut if answer is not None else False,
            )
        )

    def position(self, label: str | None) -> int | None:
        """1-based among the criteria, 0 for unclear, ``None`` for no answer: no words reach the record."""
        if label is None:
            return None
        if label == UNCLEAR:
            return 0
        labels = [name for name in self.view.criteria if name != UNCLEAR]
        return labels.index(label) + 1 if label in labels else 0

    def compare_later(
        self, backend: Backend, *, llm_label: str | None, llm_milliseconds: int | None, used: Source = Source.LLM
    ) -> None:
        """Ask the model off the caller's path, after the comparisons already waiting."""
        COMPARISONS.put(_Comparison(self, backend, llm_label, llm_milliseconds, used))


@dataclass(frozen=True, slots=True)
class _Comparison:
    pairing: Pairing
    backend: Backend
    llm_label: str | None
    llm_milliseconds: int | None
    used: Source

    def run(self) -> None:
        answer = ask_model(self.pairing.view, self.backend)
        self.pairing.record(answer, used=self.used, llm_label=self.llm_label, llm_milliseconds=self.llm_milliseconds)

    def drop(self) -> None:
        self.pairing.record(
            None, used=self.used, llm_label=self.llm_label, llm_milliseconds=self.llm_milliseconds, skipped=True
        )


def fingerprint(view: ModelView) -> str:
    payload = json.dumps([view.state, view.instructions, list(view.criteria)], ensure_ascii=False)
    return hmac.new(_FINGERPRINT_SALT, payload.encode(errors="surrogatepass"), hashlib.sha256).hexdigest()[:16]


def milliseconds_since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


# One comparison at a time per process, so assessing never competes with the decisions the model makes.
COMPARISONS = ComparisonQueue(size=16)
# Per process, so a short reply cannot be recovered from its fingerprint by trying likely replies.
_FINGERPRINT_SALT = secrets.token_bytes(32)
_LEDGER = DecisionLedger()


__all__ = [
    "COMPARISONS",
    "KINDS",
    "MAX_INPUT_TOKENS",
    "TIMEOUT_SECONDS",
    "UNCLEAR",
    "Backend",
    "Endpoint",
    "Kind",
    "KindPolicy",
    "ModelAnswer",
    "ModelView",
    "Pairing",
    "StateWindow",
    "Writer",
    "ask_model",
    "configured_backend",
    "endpoint",
    "fingerprint",
    "milliseconds_since",
    "policy",
]
