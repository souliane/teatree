"""What a red own merge request still fails: its failing jobs, and as many failing tests by name as a card holds."""

from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import checked_fact_problems, counted
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts


def failing_jobs(facts: RedPipelineFacts) -> str:
    return ", ".join(_plain(job) for job in facts.failed_jobs) or "a required job"


def still_failing(pr_url: str, facts: RedPipelineFacts, spent: str) -> str:
    """The failing jobs and as many of the failing tests by name as one checked fact of a card may show."""
    names = [test.rsplit("::", 1)[-1] for test in facts.failed_tests]
    nameable = [name for name in names if not checked_fact_problems(one_sentence(name))]
    sentences = [
        _failing_in(pr_url, facts, spent, nameable[:shown], len(names) - shown)
        for shown in range(len(nameable), -1, -1)
    ]
    return next((sentence for sentence in sentences if not checked_fact_problems(sentence)), sentences[-1])


def _failing_in(pr_url: str, facts: RedPipelineFacts, spent: str, named: list[str], unnamed: int) -> str:
    if named:
        tests = ", ".join(named) + (f" and {unnamed} more" if unnamed else "")
    else:
        tests = counted(unnamed, "failing test") if unnamed else ""
    where = f" in {tests}" if tests else ""
    return f"{pr_url} {one_sentence(f'still fails {failing_jobs(facts)}{where} after {spent}')}"


def _plain(job: str) -> str:
    return " ".join(job.split(maxsplit=1)[-1].replace("_", " ").split())
