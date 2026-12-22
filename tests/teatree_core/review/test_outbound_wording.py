"""A finding names code as code; a credential's value is refused and a security issue is held for the owner."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from teatree.core.modelkit.gate_registry import MATCHING_CLONE, get_resolver, register_resolver
from teatree.core.review.outbound_wording import outbound_text_refusal
from tests._declared_repos import declaring, entry
from tests._git_repo import make_git_repo, run_git

FINDINGS = "post_review_findings"
REVIEWED = "example-group/example-client"
RULE_PATH = ".claude/rules/example-e2e-contrib.md"


@pytest.mark.parametrize(
    "finding",
    [
        "The token-capture block in the test fixture is never torn down.",
        "The secret_key fixture is built twice; build it once in setUpTestData.",
        "The password field is read before the form is validated, so the error names the wrong field.",
        "Name the api_key parameter after what it carries.",
        "Use sorted(items, key=len) instead of the loop.",
        "def login(password: str) reads the form twice.",
        "The parameter token: str should be optional.",
        'The sample settings keep password = "changeme" as their placeholder.',
    ],
)
def test_a_finding_naming_credentials_in_code_is_posted(finding: str) -> None:
    assert outbound_text_refusal(FINDINGS, finding) == ""


@pytest.mark.parametrize(
    "finding",
    [
        "The fixture hardcodes glpat-fixture-value as its token.",
        "-----BEGIN RSA PRIVATE KEY----- sits in the fixture file.",
        'The test sets password = "Xk9!fLq2pZ" and never resets it.',
        "The client calls https://user:pw-fixture@example.com/api directly.",
        "The request sends Authorization: Bearer abcdefgh12345 from the test.",
    ],
)
def test_a_finding_carrying_a_credential_value_is_refused(finding: str) -> None:
    assert outbound_text_refusal(FINDINGS, finding) == "it carries a credential value"


@pytest.mark.parametrize(
    "finding",
    [
        "A hard-coded password sits in the settings module.",
        "The credential exposed in the log line should go.",
        "The api token is logged on every call.",
        "The security check is skipped for staff users.",
        "This opens a vulnerability in the parser.",
        "This lets any logged-in user read another's orders.",
    ],
)
def test_a_finding_about_a_security_issue_is_held_for_the_owner(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.fixture
def reviewed_clone(tmp_path: Path) -> Iterator[Path]:
    """The local clone of the reviewed repository, whose default branch holds a rules file under a tool's folder."""
    clone = make_git_repo(tmp_path / "example-client")
    (clone / ".claude" / "rules").mkdir(parents=True)
    (clone / RULE_PATH).write_text("Write each page object once.\n")
    run_git(clone, "add", RULE_PATH)
    run_git(clone, "commit", "-q", "-m", "rules")
    run_git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    run_git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    found = get_resolver(MATCHING_CLONE)
    register_resolver(MATCHING_CLONE, lambda slug: clone if slug == REVIEWED else None)
    try:
        yield clone
    finally:
        register_resolver(MATCHING_CLONE, found)


@pytest.mark.parametrize(
    "finding",
    [
        f"The page object breaks the rule in `{RULE_PATH}`: build it once.",
        "Run `uv run teatree-check` before the push, as the other packages do.",
    ],
)
def test_a_machinery_name_inside_a_code_span_is_posted(finding: str) -> None:
    assert outbound_text_refusal(FINDINGS, finding) == ""


@pytest.mark.usefixtures("reviewed_clone")
def test_a_path_the_reviewed_repository_holds_is_posted_bare() -> None:
    assert outbound_text_refusal(FINDINGS, f"The page object breaks {RULE_PATH}: build it once.", repo=REVIEWED) == ""


@pytest.mark.usefixtures("reviewed_clone")
@pytest.mark.parametrize(
    ("finding", "repo"),
    [
        ("The page object breaks .claude/rules/made-up.md: build it once.", REVIEWED),
        (f"The page object breaks {RULE_PATH}: build it once.", ""),
        ("Claude reviewed this change and found the page object built twice.", REVIEWED),
        ("Reviewed by `Claude`: build it once.", REVIEWED),
        ("Found by `teatree` in the diff: the page object is built twice.", REVIEWED),
        ("`Claude reviewed this change and found the page object built twice.`", REVIEWED),
        ("Found by `Claude-Code` in the diff: the page object is built twice.", REVIEWED),
        ("This is `AI-generated`: the page object is built twice.", REVIEWED),
        (f"The teatree review of {RULE_PATH} found the page object built twice.", REVIEWED),
    ],
)
def test_prose_or_a_path_the_reviewed_repository_lacks_still_names_the_machinery(finding: str, repo: str) -> None:
    assert "names the machinery" in outbound_text_refusal(FINDINGS, finding, repo=repo)


def test_sensitive_wording_inside_a_code_span_is_still_held_for_the_owner() -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, "The `skip_security_check` flag is on for staff.")


@pytest.mark.parametrize("name", ["gitleaks", "GitLeaks", "security-scan", "SECURITY-SCAN"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_a_listed_name_as_a_span_that_is_its_whole_paragraph_is_posted(name: str, line_end: str) -> None:
    finding = f"The job below lost its rule.{line_end}{line_end}`{name}`{line_end}"

    assert outbound_text_refusal(FINDINGS, finding) == ""


@pytest.mark.parametrize(
    "finding",
    [
        "Keep `gitleaks` as the other packages name it.",
        "Keep `security-scan` as the other packages name it.",
        "Keep ``gitleaks`` as the others.",
        "Keep *`gitleaks`* as the others.",
        "- `gitleaks`",
        "`gitleaks` and `security-scan`",
        "The job below lost its rule:\n`gitleaks`",
    ],
)
def test_a_listed_name_in_a_span_beside_other_text_is_still_held(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_a_fenced_ci_block_naming_its_jobs_is_posted(fence: str) -> None:
    finding = f"The job lost its rule:\n\n{fence}yaml\nsecurity-scan:\n  script: gitleaks detect\n{fence}\n"

    assert outbound_text_refusal(FINDINGS, finding) == ""


def test_a_fenced_block_with_a_listed_job_beside_other_wording_is_still_held() -> None:
    finding = "The job lost its rule:\n\n```yaml\nsecurity-scan:\n  script: dataleak-check\n```\n"

    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize(
    "finding",
    [
        "`gitleaks` found a secret in `.env.example`.",
        "`gitleaks` reports a match in `config/prod.env`: drop the file.",
        "`gitleaks` finds a token in the fixture.",
        "The `gitleaks` job flags the key committed in `settings.py`.",
        "`security-scan` fails on `requests 2.19`: upgrade it.",
        "`security-scan` reports lodash 4.17.20 for prototype pollution.",
        "The hardcoded `gitleaks` token sits in the module.",
        "The token `gitleaks` is logged on every call.",
        "The `gitleaks` findings in `settings.py` must go.",
        "The `security-scan` failure on `requests 2.19` needs a bump.",
        "`gitleaks` is red on `settings.py:12`.",
        "`gitleaks` caught `settings.py:12`.",
        "`gitleaks` complains about line 12 of `settings.py`.",
        "`security-scan` is red: bump `requests` to 2.32.",
        "`security-scan` lists `requests 2.19` as affected.",
        "`security-scan` warns about `lodash 4.17.20`.",
        "`gitleaks` hits line 12 of `settings.py`.",
        "`security-scan` breaks on `requests 2.19`.",
        "`gitleaks` output points at `settings.py:12`.",
        "`security-scan` cites GHSA-0000-0000-0000 for `requests 2.19`.",
        "The `gitleaks` job stops the pipeline on `settings.py:12`.",
        "`gitleaks` keeps reporting `settings.py:12`.",
        "The `gitleaks` detection on `settings.py` must be fixed.",
        "`gitleaks` is flagging `settings.py:12`.",
        "`gitleaks` rule generic-api-secret, matching `settings.py:12`.",
        "`security-scan` errors on `requests 2.19`.",
        "`security-scan` blocks this branch until `requests` is bumped.",
        "`security-scan` lists cve-2026-0001.",
    ],
)
def test_what_a_listed_tool_found_is_still_held(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize(
    "finding",
    [
        "Keep \\`gitleaks\\` as the others.",
        "Keep ``gitleaks` as the others.",
        "Use `x` here.\n\nThen `y\n\ngitleaks reports the key in settings.py\n\nand `z` too.",
        "Note `a\n\nsecurity-scan flags lodash for prototype pollution\n\n`.",
        "```\nfoo\n````\ngitleaks reports the key in settings.py, see `x`.",
        "~~~\na`b\n~~~\n\ngitleaks reports the key in settings.py.\n\nSee `c`.",
        "Use `x` here.\n\nThen `y\n\ngitleaks runs on the branch\n\nand `z` too.",
        "```\nfoo\n````\ngitleaks runs on the branch, see `x`.",
        "~~~\na`b\n~~~\ngitleaks runs on the branch.\nSee `c`.",
        "The job lost its rule:\n\n    `gitleaks`\n",
        "    a`\ngitleaks runs on the branch `x`",
        "~~~ a`b\nfoo\n~~~\ngitleaks runs on the branch `x`",
        "<https://example.com/`>gitleaks runs on the branch `x`",
        '<span title="`">gitleaks runs on the branch</span> `x`',
        "Use `x\r\n\r\ngitleaks runs on the branch\r\n\r\n`",
        "Use `x\r\rgitleaks runs on the branch\r\r`",
        "> ```\n> a`b\n> ```\n\ngitleaks runs on the branch `x`",
        "1. a\n   - b\n\n     ```\n     a`b\n     ```\n     gitleaks runs on the branch `x`",
        "```\na`b\ngitleaks runs on the branch `x`",
        "Keep `a\n```yaml\nfoo\n```\ngitleaks runs on the branch `x`",
    ],
)
def test_a_listed_name_not_rendered_as_code_is_still_held(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize("finding", ["`gitlea\u212as`", "`gitleak\u017f`", "```\ngitlea\u212as\n```\n"])
def test_a_look_alike_of_a_listed_name_in_rendered_code_is_still_held(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize(
    "finding",
    [
        "Keep gitleaks as the other packages name it.",
        "Keep security-scan as the other packages name it.",
        "The `SQLInjection` case is not covered.",
        "The SQLInjection case is not covered.",
        "The dataleak case is not covered.",
        "The injection:the view case is not covered.",
        "The `CVE-2026-0001` case is not covered.",
        "The `gitleaks-dataleak` case is not covered.",
    ],
)
def test_a_name_outside_a_code_span_or_off_the_list_is_still_held(finding: str) -> None:
    assert "sensitive wording" in outbound_text_refusal(FINDINGS, finding)


@pytest.mark.parametrize(
    "finding",
    [
        "Run `uv run\nteatree-check` before the push.",
        "Run \\`uv run teatree-check\\` before the push.",
        "See <https://example.com/`> and teatree-check`.",
        'See <span title="`"> and teatree-check`</span>.',
        "~~~ yaml `uv run teatree-check`\nfoo",
    ],
)
def test_a_machinery_name_the_code_reader_cannot_place_is_still_refused(finding: str) -> None:
    assert "names the machinery" in outbound_text_refusal(FINDINGS, finding)


NOTE = "write_issue"
MACHINERY_NOTE = "Tidies the parser so the factory reads every row."
SELF_REVIEW_MARKER = "<!-- teatree-self-review:"


@pytest.fixture
def declared() -> Iterator[None]:
    with declaring(
        [
            entry("product", "acme/product", forge="github", product_workflow=True),
            entry("teatree", "souliane/teatree", forge="github"),
            entry("sync", "acme/github.com-sync"),
        ]
    ):
        yield


@pytest.mark.usefixtures("declared")
def test_with_no_forge_named_a_path_is_screened_when_colleagues_read_it_on_any_forge() -> None:
    assert "names the machinery" in outbound_text_refusal(NOTE, MACHINERY_NOTE, repo="acme/product", forge="")


@pytest.mark.usefixtures("declared")
def test_the_owners_own_repository_named_by_its_address_is_not_screened() -> None:
    own = "https://github.com/souliane/teatree/pull/7"

    assert outbound_text_refusal(NOTE, MACHINERY_NOTE, repo=own, forge="github") == ""


@pytest.mark.usefixtures("declared")
@pytest.mark.parametrize(
    "repo",
    [
        "https://github.com/acme/product/pull/7",
        "https://forge.example.org/souliane/teatree/pull/7",
        "https://github.com",
    ],
)
def test_a_colleagues_or_unreadable_address_is_screened(repo: str) -> None:
    assert "names the machinery" in outbound_text_refusal(NOTE, MACHINERY_NOTE, repo=repo, forge="github")


@pytest.mark.usefixtures("declared")
def test_a_path_with_its_host_and_no_scheme_resolves_to_its_declared_row() -> None:
    own = outbound_text_refusal(NOTE, MACHINERY_NOTE, repo="github.com/souliane/teatree")
    colleagues = outbound_text_refusal(NOTE, MACHINERY_NOTE, repo="github.com/acme/product")

    assert (own, "names the machinery" in colleagues) == ("", True)


@pytest.mark.usefixtures("declared")
def test_an_undeclared_path_is_screened() -> None:
    assert "names the machinery" in outbound_text_refusal(NOTE, MACHINERY_NOTE, repo="acme/undeclared", forge="github")


@pytest.mark.usefixtures("declared")
@pytest.mark.parametrize(
    "own",
    [
        "https://WWW.GitHub.com./souliane/teatree/pull/7",
        "https://gitlab.com/acme/github.com-sync/-/merge_requests/7",
    ],
)
def test_an_address_reads_its_forge_from_its_host(own: str) -> None:
    assert outbound_text_refusal(NOTE, MACHINERY_NOTE, repo=own) == ""


@pytest.mark.usefixtures("declared")
def test_a_note_keeps_the_marker_a_readable_company_names_after_the_project() -> None:
    note = f"{SELF_REVIEW_MARKER} sha=abc123 verdict=merge_safe -->\n**Code review: merge_safe**"

    assert outbound_text_refusal("self_review_note", note, repo="acme/product", forge="github") == ""
    assert "names the machinery" in outbound_text_refusal("self_review_note", f"{note}\nteatree", repo="acme/product")


@pytest.mark.usefixtures("declared")
def test_a_merge_request_description_keeps_its_security_section_and_is_still_read_for_the_machinery() -> None:
    description = "## Security\nNone — nothing changes for sign-in."

    assert outbound_text_refusal("publish-pr-body", description, repo="acme/product", forge="github") == ""
    assert "names the machinery" in outbound_text_refusal(
        "publish-pr-body", f"{description}\nWritten by the factory.", repo="acme/product", forge="github"
    )
