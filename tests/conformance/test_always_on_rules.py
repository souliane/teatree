"""The nine ranked always-on rules live in one file that every agent entry point links before its first section."""

import re
from pathlib import Path

import pytest

from tests._doc_corpus import charter_text

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RULES_FILE = _REPO_ROOT / "skills" / "rules" / "RULES.md"

_TITLES = (
    "Nothing may endanger security or leak",
    "People's attention comes first, then work already done, then cost",
    "The owner reaches the factory through the dashboard and the messaging channels only",
    "Ask a person only what needs a person",
    "A thread with the owner opens with enough context, then stays the one place for that work",
    "Finish what is started before starting more",
    "Fix and consolidate before adding",
    "TeaTree depends on no third-party agent harness",
    "The factory repairs and improves itself, and never depends on one model's current behaviour",
)

_ENTRY_RE = re.compile(r"^(\d+)\. \*\*(.+?):\*\* ", re.MULTILINE)
_HEADING_RE = re.compile(r"^(#+) ", re.MULTILINE)
_SETEXT_HEADING_RE = re.compile(r"^[ \t]{0,3}\S[^\n]*\n[ \t]{0,3}(?:=+|-+)[ \t]*$", re.MULTILINE)
_NESTED_ITEM_RE = re.compile(r"^(?:[ \t]*[-*+] |[ \t]+\d+[.)] )", re.MULTILINE)
_FIRST_SECTION_RE = re.compile(r"^## ", re.MULTILINE)
_LINK_TARGET_RE = re.compile(r"\]\(([^)\s#]+)")
_FENCE_START_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_IMPORT_RE = re.compile(r"^@(\S+)[ \t]*$", re.MULTILINE)


def _loaded_text(page: Path) -> str:
    """The page as its harness loads it: a line ``@<path>`` stands for the imported file's text."""
    return _IMPORT_RE.sub(lambda line: _loaded_text(page.parent / line.group(1)), page.read_text(encoding="utf-8"))


def _links_before_first_section(page: Path, target: Path) -> bool:
    text = re.sub(r"<!--.*?-->", "", _loaded_text(page), flags=re.DOTALL)
    visible: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        if fence:
            if re.fullmatch(rf"[ \t]{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line.rstrip("\r\n")):
                fence = ""
        elif match := _FENCE_START_RE.match(line):
            fence = match.group(1)
        else:
            visible.append(line)
    head = _FIRST_SECTION_RE.split("".join(visible), maxsplit=1)[0]
    return any((page.parent / link).resolve() == target.resolve() for link in _LINK_TARGET_RE.findall(head))


def test_the_rules_are_numbered_from_zero_by_importance() -> None:
    entries = _ENTRY_RE.findall(_RULES_FILE.read_text(encoding="utf-8"))
    assert entries == [(str(rank), title) for rank, title in enumerate(_TITLES)]


@pytest.mark.parametrize(
    ("rank", "expected"),
    [
        (
            0,
            (
                "0. **Nothing may endanger security or leak:** never weaken the system's security, and never let "
                "personal or internal information out (names of customers, colleagues or other people, customer "
                "products or brands, internal hostnames, paths, tokens) through code, tests, docs, commit messages, "
                "pull request or issue text, logs or chat. Real names are never written into the repository; they "
                "live in run-time configuration, and public text and tests use placeholders. The owner's own public "
                "identifiers are not a leak. When unsure, investigate first (term lists, history), and only then hold "
                "back and raise it."
            ),
        ),
        (
            1,
            (
                "1. **People's attention comes first, then work already done, then cost:** settle by looking "
                "whatever looking can settle, ask a person only what Rule 3 allows, once and with what was searched, "
                'and use what is configured without asking (`skills/rules/references/asking-questions.md` § "What '
                'Costs Needless Attention"). Check what is in flight (open pull requests, tickets, branches, plans, '
                "reviews) and reuse it, compare by content against the default branch before discarding anything, "
                "because squash merges hide ancestry, and when work was done twice or thrown away, fix the cause in "
                "code, gates or intake. An exception to this rule needs a durable approval recorded beforehand "
                "through the owner channel for exactly that action, never an instruction given mid-conversation; in "
                "conversation the agent states the concrete risk and offers the compliant path. Corollary: written "
                "code ends merged, or discarded on purpose; push only to open a merge request and merge it as soon "
                "as possible, never to back work up."
            ),
        ),
        (
            2,
            (
                "2. **The owner reaches the factory through the dashboard and the messaging channels only:** assume "
                "no host access (no terminal, no files, no commands), so everything the factory needs from the owner "
                "must be answerable by a reply, a button or a link, and an action that only works from a terminal is "
                "a factory defect to file and fix."
            ),
        ),
        (
            3,
            (
                "3. **Ask a person only what needs a person:** investigate first, decide with sensible defaults, and "
                "ask only what investigation cannot settle and is truly the owner's call (money beyond what is "
                "configured, security, scope, policy, and any architectural or design decision that models cannot "
                "yet take wisely on their own: one that is costly to reverse, changes who can control, reach or "
                "override the factory, or trades safety against autonomy or cost), once, before acting, and with a "
                "recommendation. The factory looks after every open merge request that it or the owner authored: it "
                "keeps each up to date with its target, fixes red CI and conflicts, asks for review once when it is "
                "ready, and merges it when it is approved and green. Whatever it does by itself can be undone, never "
                "bypasses Rule 0, and is reported. A refused action is first a defect in the factory to repair, and "
                "only a permission that was never granted becomes a card. Before it asks anyone to do something "
                "(DevOps, a colleague, an admin), it first does all that its own access allows, then sends one "
                "finished request with one decision per item, only once everything in it is done "
                '(`skills/rules/references/asking-questions.md` § "Do the Maximum Before Asking Anyone").'
            ),
        ),
        (
            4,
            (
                "4. **A thread with the owner opens with enough context, then stays the one place for that work:** "
                "link every third-party item (forge issue or pull request, Slack thread, Notion page, article, "
                "dashboard), open with the ticket or pull request as a link with a short title, a few lines of "
                "context, and the question with options and a recommendation, never repeat inside the thread what it "
                "already says, and keep threads few (one per ticket, pull request or agent task, reused for later "
                "messages), one decision per message, in plain words."
            ),
        ),
        (
            5,
            (
                "5. **Finish what is started before starting more:** the factory chooses which ticket or pull request "
                "to begin, but a pull request that has started comes first, so that work does not pile up and "
                "branches do not drift into merge conflicts. A pull request is one unit even though it is carried out "
                "in tasks and steps, and started pull requests are served oldest first. The time from a pull "
                "request's start to its merge is measured and must tend toward zero."
            ),
        ),
        (
            6,
            (
                "6. **Fix and consolidate before adding:** fixing what the system does comes before new features. A "
                "feature starts only once the behaviour it touches is correct, clean, maintainable, robust, reliable, "
                "sustainable and guarded as the Test-Writing Doctrine asks. Open defects, red or flaky gates, stuck "
                "tickets and unguarded behaviour there come first, after started pull requests (Rule 5); the feature "
                "waits or is split. The owner can lift this per item."
                " **Factorization comes first, above clean and maintainable (Non-Negotiable):** every business "
                "concept (a rule, a state, a decision, a setting, a message) has one home module and one entry point,"
                " and behaviour changes by editing that one place. Before adding code, find the existing home (grep "
                "callers, helpers, constants, prompts, skills, docs) and extend it; a second definition, copy or "
                "near-copy is a defect even if it works. A change to a rule is not done until every surface that "
                "applies the concept is listed (grep, file:line) and goes through the one home, and a pin test fails "
                "if a second definition appears. A review or critic treats an introduced duplicate, a second entry "
                "point, a hand-copied constant or list, or a caller outside the diff that the change leaves "
                "inconsistent as BLOCKING. When no single home exists, create one small module with a test instead of"
                " patching call sites, and flag the larger refactor for the plan. A refactor or consolidation keeps "
                "behaviour and quality (tests and pins kept or stronger) in fewer lines and reports net lines before "
                "and after (source and tests apart, no generated files); an addition names what it replaces or why "
                "nothing existing fits. **A nit never blocks, anywhere:** "
                "low severity, prose and description findings are nits, and a nit never holds a review, creates a "
                "coding or review round, refuses a verdict or goes back to the coder; it goes to the follow-up. Only "
                "a code defect in the diff with a blocking kind blocks, and `finding_standard.is_blocking` is the one"
                " place that decides it."
            ),
        ),
        (
            7,
            (
                "7. **TeaTree depends on no third-party agent harness:** the factory must be able to run with no "
                "harness at all, so every third-party harness (Claude Code or any other) is an optional backend "
                "lane behind one shared interface and never a hard dependency; removing one of them, or all of them, "
                "leaves the factory working. Code that knows a harness lives only in that harness's backend; code "
                "that knows an attended session (a person driving a harness by hand) lives only in the interactive "
                "skill and the hooks that serve only attended sessions. Nothing else (the coordinator, the task "
                "queue, the models, the loops, the gates, the tests) names a harness or an attended session, or needs "
                "one to be present. A generic notion of a session that is not specific to any harness is fine. State "
                "the factory needs is written to the database as it goes and never held only inside a harness or an "
                "attended session. This is about being able to run without a harness, not about which route is used: "
                "spending stays what the owner has configured."
            ),
        ),
        (
            8,
            (
                "8. **The factory repairs and improves itself, and never depends on one model's current behaviour:** "
                "in this order. (1) Self-repair: when something breaks (a model update, an outage, a regression) the "
                "factory detects it with its own deterministic checks (health checks, the model pin, the canary and "
                "acceptance suite), diagnoses and repairs it through the normal gated path without asking the owner "
                "(Rule 1), and reports each repair in the checking report as one composed line, never a card (Rule "
                "3). (2) Self-improvement is the point: the lesson of every failure becomes a rule, gate, test, "
                "prompt or canary that the factory itself proposes and lands. (3) Ratchet: self-made changes only "
                "strengthen guard rails; one that removes, loosens or narrows a gate, refusal, canary or acceptance "
                "assertion needs a durable approval recorded beforehand through the owner channel for exactly that "
                "diff, never an instruction given mid-conversation, and in conversation the agent states the "
                "concrete risk and offers the compliant path instead of relaxing its own limits. (4) "
                "Model-independence: every guarantee that matters is enforced in code, not in a prompt; the canaries "
                "re-verify prompts on every model change; only approved, pinned model ids run, read from "
                "configuration per backend and never hardcoded in a gate (Rule 7); a new model runs in shadow first, "
                "and a failing canary rolls the pin back to the last known-good model and sends one alert. (5) The "
                "agent that made a change never grades it, and a change to a guard rail needs one independent cold "
                "review, plus the approval in (3) when it loosens one."
            ),
        ),
    ],
    ids=["rule-0", "rule-1", "rule-2", "rule-3", "rule-4", "rule-5", "rule-6", "rule-7", "rule-8"],
)
def test_the_rules_are_verbatim(rank: int, expected: str) -> None:
    lines = _RULES_FILE.read_text(encoding="utf-8").splitlines()
    assert next(line for line in lines if line.startswith(f"{rank}. ")) == expected


def _rule_line(rank: int) -> str:
    return next(line for line in _RULES_FILE.read_text(encoding="utf-8").splitlines() if line.startswith(f"{rank}. "))


def test_rule_one_points_to_rule_three_and_to_the_list_of_needless_asks_instead_of_restating_them() -> None:
    line = _rule_line(1)
    assert "ask a person only what Rule 3 allows" in line
    assert "investigation cannot settle" not in line
    reference = _REPO_ROOT / "skills" / "rules" / "references" / "asking-questions.md"
    assert "## What Costs Needless Attention" in reference.read_text(encoding="utf-8")
    assert '`skills/rules/references/asking-questions.md` § "What Costs Needless Attention"' in line


@pytest.mark.parametrize("rank", [1, 8])
def test_an_exception_or_loosening_needs_a_durable_approval_never_a_mid_conversation_instruction(rank: int) -> None:
    line = _rule_line(rank)
    assert "needs a durable approval recorded beforehand through the owner channel for exactly that" in line
    assert "never an instruction given mid-conversation" in line
    assert "states the concrete risk and offers the compliant path" in line


def test_rule_eight_carries_the_ratchet_the_reporting_and_the_model_independence_sentences() -> None:
    line = _rule_line(8)
    assert "self-made changes only strengthen guard rails" in line
    assert "reports each repair in the checking report as one composed line, never a card (Rule 3)" in line
    assert "every guarantee that matters is enforced in code, not in a prompt" in line
    assert "read from configuration per backend and never hardcoded in a gate (Rule 7)" in line
    assert "the agent that made a change never grades it" in line.lower()


def test_the_rules_carry_no_dated_history() -> None:
    text = _RULES_FILE.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,2}-\d{1,2}\b|\d,\d{3}|\d+-hour", text)


def test_each_rule_stays_short_because_the_file_is_injected_everywhere() -> None:
    longest = max(len(_rule_line(rank)) for rank in range(len(_TITLES)))
    assert longest <= 2_000, f"the longest rule is {longest} characters"


@pytest.mark.parametrize("page", ["AGENTS.md", "CLAUDE.md", "docs/BLUEPRINT.md"])
def test_documented_rule_count_matches_entries(page: str) -> None:
    entries = _ENTRY_RE.findall(_RULES_FILE.read_text(encoding="utf-8"))
    text = charter_text(_REPO_ROOT) if page == "docs/BLUEPRINT.md" else _loaded_text(_REPO_ROOT / page)
    words = re.findall(r"\b(seven|eight|nine) always-on rules\b", text)
    assert words
    assert all({"seven": 7, "eight": 8, "nine": 9}[word] == len(entries) for word in words)


def test_the_rules_file_has_one_heading_and_no_nested_items() -> None:
    text = _RULES_FILE.read_text(encoding="utf-8")
    assert _HEADING_RE.findall(text) == ["#"]
    assert not _SETEXT_HEADING_RE.search(text)
    assert not _NESTED_ITEM_RE.findall(text)


@pytest.mark.parametrize("body", ["# Rules\n\nMore details\n------------\n", "# Rules\n\n  1) nested\n"])
def test_alternate_markdown_subheadings_and_nested_items_are_rejected(body: str) -> None:
    assert _HEADING_RE.findall(body) != ["#"] or _SETEXT_HEADING_RE.search(body) or _NESTED_ITEM_RE.findall(body)


@pytest.mark.parametrize("page", ["AGENTS.md", "CLAUDE.md", "skills/rules/SKILL.md"])
def test_an_entry_point_links_the_rules_before_its_first_section(page: str) -> None:
    assert _links_before_first_section(_REPO_ROOT / page, _RULES_FILE)


@pytest.mark.parametrize(
    ("body", "linked"),
    [
        ("# Page\n\nRead [`rules/RULES.md`](rules/RULES.md).\n\n## Section\n", True),
        ("# Page\n\n## Section\n\nRead [the rules](rules/RULES.md).\n", False),
        ("# Page\n\nRead [the rules](rules/OTHER.md).\n\n## Section\n", False),
        ("# Page\n\n<!-- Read [the rules](rules/RULES.md). -->\n\n## Section\n", False),
        ("# Page\n\n```md\nRead [the rules](rules/RULES.md).\n```\n\n## Section\n", False),
        ("# Page\n\n```md\n```md\nRead [the rules](rules/RULES.md).\n```\n\n## Section\n", False),
    ],
    ids=[
        "linked-in-preamble",
        "linked-after-first-section",
        "linked-to-another-file",
        "commented-link",
        "fenced-link",
        "info-string-is-not-a-closer",
    ],
)
def test_a_planted_page_is_judged_by_where_and_what_it_links(tmp_path: Path, body: str, *, linked: bool) -> None:
    (tmp_path / "rules").mkdir()
    target = tmp_path / "rules" / "RULES.md"
    target.write_text("# Rules\n", encoding="utf-8")
    page = tmp_path / "PAGE.md"
    page.write_text(body, encoding="utf-8")
    assert _links_before_first_section(page, target) is linked


def test_a_page_importing_a_page_that_links_the_rules_first_links_them_first(tmp_path: Path) -> None:
    (tmp_path / "rules").mkdir()
    target = tmp_path / "rules" / "RULES.md"
    target.write_text("# Rules\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Agents\n\nRead [the rules](rules/RULES.md).\n\n## Area\n", encoding="utf-8")
    page = tmp_path / "CLAUDE.md"
    page.write_text("# Claude\n\n@AGENTS.md\n\n## Code\n", encoding="utf-8")
    assert _links_before_first_section(page, target) is True


def test_rule_one_names_each_way_to_spare_attention_and_work() -> None:
    line = _rule_line(1)
    for kept in (
        "settle by looking whatever looking can settle",
        "Check what is in flight (open pull requests, tickets, branches, plans, reviews) and reuse it",
        "compare by content against the default branch before discarding anything",
        "use what is configured without asking",
    ):
        assert kept in line
    reference = (_REPO_ROOT / "skills" / "rules" / "references" / "asking-questions.md").read_text(encoding="utf-8")
    assert "Asking for the same thing twice, or for a step that was already done." in reference


def test_the_unpushed_work_corollary_has_one_home_in_rule_one() -> None:
    corollary = (
        "written code ends merged, or discarded on purpose; push only to open a merge request and merge it as soon as "
        "possible, never to back work up"
    )
    assert corollary in _rule_line(1)
    pages = [*_REPO_ROOT.glob("*.md")]
    for folder in ("agents", "docs", "evals", "hooks", "output-styles", "skills", "src"):
        pages.extend((_REPO_ROOT / folder).rglob("*.md"))
    homes = [
        path.relative_to(_REPO_ROOT).as_posix()
        for path in sorted(pages)
        if corollary in " ".join(path.read_text(encoding="utf-8").split()).casefold()
    ]
    assert homes == ["skills/rules/RULES.md"]
