PART_BRANCH_MARKER = "--part-"


def part_branch_name(ticket_branch: str, name: str) -> str:
    return f"{ticket_branch}{PART_BRANCH_MARKER}{name}"


def is_part_branch(branch: str) -> bool:
    return PART_BRANCH_MARKER in branch
