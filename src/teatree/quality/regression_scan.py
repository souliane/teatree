"""Run the named regression-detector ast-grep rules and parse their findings.

ast-grep is not a teatree runtime dependency: it is pinned (``ASTGREP_PIN``) and
resolved from a version-checked local ``ast-grep``/``sg`` or through
``uvx --from ast-grep-cli==<pin> ast-grep``. Here it is invoked so the
conformance test (and any caller) runs the SAME pinned engine without adding
ast-grep to the project lock.

A future pin bump fails the explicit ``test_engine_is_invocable`` pin rather than
a silent CI no-op.

The scan is restricted to the rule ids declared under the config directory
(``--filter``) so ast-grep's built-in ``unused-suppression`` lint — which fires
on every ``# ast-grep-ignore`` comment left for an *unrelated* ruleset (the
ac-django hooks) — never leaks into the regression findings.
"""

import json
import shutil
from collections.abc import Sequence
from pathlib import Path

import yaml

from teatree.paths import teatree_source_root
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

ASTGREP_PIN = "0.44.1"


class AstGrepUnavailableError(RuntimeError):
    def __init__(self, reason: str, *, findings: Sequence[dict] = ()) -> None:
        super().__init__(f"ast-grep engine unavailable: {reason}")
        self.findings = tuple(findings)


class NoBlockingRulesError(RuntimeError):
    def __init__(self, config_dir: Path) -> None:
        super().__init__(f"no ast-grep rules under {config_dir}")


def _astgrep_argv() -> list[str]:
    for binary in ("ast-grep", "sg"):
        local = shutil.which(binary)
        if local is None:
            continue
        try:
            version = run_allowed_to_fail([local, "--version"], expected_codes=None, timeout=5)
        except (OSError, TimeoutExpired):
            continue
        if version.returncode == 0 and version.stdout.strip() == f"ast-grep {ASTGREP_PIN}":
            return [local]
    if shutil.which("uvx") is not None:
        return ["uvx", "--from", f"ast-grep-cli=={ASTGREP_PIN}", "ast-grep"]
    reason = f"neither 'uvx' nor a pinned ast-grep {ASTGREP_PIN} is available"
    raise AstGrepUnavailableError(reason)


def astgrep_invocable() -> bool:
    try:
        argv = _astgrep_argv()
    except AstGrepUnavailableError:
        return False
    result = run_allowed_to_fail([*argv, "--version"], expected_codes=None, timeout=180)
    return result.returncode == 0


def _declared_rule_ids(config_dir: Path) -> tuple[str, ...]:
    ids: list[str] = []
    for rule_file in sorted(config_dir.glob("*.yml")):
        loaded = yaml.safe_load(rule_file.read_text(encoding="utf-8"))
        rule_id = loaded.get("id") if isinstance(loaded, dict) else None
        if isinstance(rule_id, str):
            ids.append(rule_id)
    return tuple(ids)


def scan_findings(config_dir: Path, root: Path | None = None, *, paths: Sequence[Path] | None = None) -> list[dict]:
    """Run the blocking rules over the tree, or only over *paths* when given.

    ``paths=None`` (the default) scans the whole tree under *root* — the CI backstop
    path, byte-identical to before this kwarg existed. A NON-empty *paths* appends
    those files as positional args so ast-grep scans ONLY them (the push gate's
    scoped Engine B). An EMPTY *paths* means "no files in scope" and returns ``[]``
    WITHOUT invoking ast-grep — an empty positional list would make ast-grep scan
    the whole tree, the opposite of the intent, so it is short-circuited.
    """
    base = root or teatree_source_root()
    rule_ids = _declared_rule_ids(config_dir)
    if not rule_ids:
        raise NoBlockingRulesError(config_dir)
    if paths is not None and len(paths) == 0:
        return []
    sgconfig = _sgconfig_for(config_dir)
    cmd = [
        *_astgrep_argv(),
        "scan",
        "--config",
        str(sgconfig),
        "--filter",
        "|".join(rule_ids),
        "--json",
        *([str(p) for p in paths] if paths is not None else []),
    ]
    try:
        result = run_allowed_to_fail(cmd, expected_codes=None, cwd=base, timeout=600)
    except (OSError, TimeoutExpired) as exc:
        raise AstGrepUnavailableError(str(exc)) from exc
    return _scan_output(result.stdout, result.stderr, result.returncode)


def _scan_output(stdout: str, stderr: str, returncode: int) -> list[dict]:
    """Keep confirmed findings even when the pinned scanner failed to read part of the checkout."""
    if not stdout.strip():
        reason = f"no JSON output (stderr: {stderr.strip()})"
        raise AstGrepUnavailableError(reason)
    try:
        matches = json.loads(stdout)
    except ValueError as exc:
        raise AstGrepUnavailableError(str(exc)) from exc
    if not isinstance(matches, list):
        reason = "expected a JSON list of findings"
        raise AstGrepUnavailableError(reason)

    # ast-grep prints uppercase ERROR for unreadable paths even on exit 0.
    # An error-level rule match instead produces findings and exit 1.
    errors = [line for line in stderr.splitlines() if line.startswith("ERROR:")]
    findings = []
    for match in matches:
        try:
            findings.append(_normalize(match))
        except (KeyError, TypeError) as exc:
            errors.append(f"invalid finding ({exc})")
    if returncode != 0 and not (returncode == 1 and findings):
        errors.append(f"scan exited {returncode}: {stderr.strip()}")
    if errors:
        raise AstGrepUnavailableError("\n".join(errors), findings=findings)
    return findings


def _sgconfig_for(config_dir: Path) -> Path:
    sgconfig = config_dir.parent / "sgconfig.yml"
    if sgconfig.is_file():
        return sgconfig
    reason = f"no sgconfig.yml beside {config_dir}"
    raise AstGrepUnavailableError(reason)


def _normalize(match: dict) -> dict:
    return {
        "check_id": match["ruleId"],
        "path": match["file"],
        "start": {"line": match["range"]["start"]["line"]},
    }
